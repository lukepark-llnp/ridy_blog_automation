#!/usr/bin/env python3
"""
네이버(Aside) 세션 가드 — keep-alive(세션 롤포워드) + 견고한 만료 감지 + 자동복구.

현재 봇은 Aside.app 영속 프로필(네이버 1회 로그인→유지)로 발행한다. 세션이 죽는 두 경우:
 (1) Aside MCP 일시 먹통(재부팅 직후 등) → 옛 체크는 이를 "세션 만료"로 오분류해 가짜 알림.
 (2) 네이버가 재인증 요구(진짜 만료) → 캡차·2FA 때문에 사람이 Aside 창에서 1회 로그인 필요.

이 가드가 하는 일 (cron 하루 여러 번):
 1) 발행 중이면(publisher.lock 점유) 비켜남 — 봇 발행 절대 방해 안 함.
 2) Aside.app 실행 보장(없으면 `open -a Aside` + 대기). 불안정하면 재기동.
 3) 세션 체크(= 글쓰기 에디터 열기 → AsideMCP가 소유 탭 자동정리). *이 행위 자체가 세션 warming.*
 4) 실패를 정확히 분류(가짜경보 박멸):
      valid            → 조용히 로그.
      aside_unstable   → Aside 재기동 후 재시도. 끝내 실패만 저강도 알림(만료 아님 명시).
      login_required   → 진짜 만료: Aside를 앞으로 + 로그인창 열고 Slack 원터치 안내.
      draft_review/account_mismatch/unknown → 해당 안내.
 5) 같은 사유 N시간 내 재알림 디듑.

⚠️ 네이버 ID/PW 무인 자동입력은 캡차·2FA·기기등록 → 계정정지(봇 전체 마비) 위험이라 **절대 안 함**.
   재로그인은 사람이 Aside 창에서 1회(원터치). 그 외 모든 복구는 자동.
"""
import sys, os, json, time, subprocess, logging, fcntl
from pathlib import Path
from datetime import datetime, timedelta, timezone

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))
from config import settings

LOGIN_URL = ("https://nid.naver.com/nidlogin.login?mode=form&url="
             "https%3A%2F%2Fblog.naver.com%2F" + settings.naver_id)
LOCK_FILE = BASE / "output" / "aside_jobs" / "publisher.lock"
STATUS_FILE = BASE / "output" / "session_guard_status.json"
ALERT_DEDUP_HOURS = 6

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    handlers=[logging.StreamHandler(sys.stdout),
              logging.FileHandler(BASE / "session_guard.log")],
)
log = logging.getLogger("session_guard")


def _env(key):
    v = os.environ.get(key)
    if v:
        return v
    envf = BASE / ".env"
    if envf.exists():
        for line in envf.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line.startswith(f"{key}="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    return ""


def slack(text):
    token, channel = _env("SLACK_BOT_TOKEN"), _env("SLACK_CHANNEL_ID")
    if not token or not channel:
        log.error("Slack 토큰/채널 없음 — 알림 못 보냄")
        return
    try:
        import requests
        r = requests.post(
            "https://slack.com/api/chat.postMessage",
            headers={"Authorization": f"Bearer {token}",
                     "Content-Type": "application/json; charset=utf-8"},
            json={"channel": channel, "text": text, "mrkdwn": True}, timeout=10)
        log.info(f"Slack 알림 ok={r.json().get('ok')}")
    except Exception as e:
        log.error(f"Slack 실패: {e}")


def _status():
    try:
        return json.loads(STATUS_FILE.read_text())
    except Exception:
        return {}


def _save_status(d):
    STATUS_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATUS_FILE.write_text(json.dumps(d, ensure_ascii=False, indent=2))


def _should_alert(reason):
    last = _status().get("last_alert", {})
    if last.get("reason") == reason:
        try:
            ts = datetime.fromisoformat(last["ts"])
            if datetime.now(timezone.utc) - ts < timedelta(hours=ALERT_DEDUP_HOURS):
                return False
        except Exception:
            pass
    return True


def _mark_alert(reason):
    st = _status()
    st["last_alert"] = {"reason": reason, "ts": datetime.now(timezone.utc).isoformat()}
    _save_status(st)


def aside_pid():
    r = subprocess.run(["pgrep", "-x", "Aside"], capture_output=True, text=True)
    return r.stdout.strip()


def ensure_aside(wait=45):
    if aside_pid():
        return True
    log.info("Aside 미실행 → open -a Aside")
    subprocess.run(["open", "-a", "Aside"], capture_output=True)
    deadline = time.time() + wait
    while time.time() < deadline:
        time.sleep(3)
        if aside_pid():
            time.sleep(6)  # MCP 준비 settle
            return True
    return False


def restart_aside():
    log.warning("Aside 재기동 (killall → open)")
    subprocess.run(["killall", "Aside"], capture_output=True)
    time.sleep(4)
    return ensure_aside()


def classify_exc(e):
    s = str(e)
    if "LOGIN_REQUIRED" in s or "nid.naver.com" in s:
        return "login_required", s
    if "DRAFT_REVIEW_REQUIRED" in s:
        return "draft_review", s
    if "ACCOUNT_MISMATCH" in s:
        return "account_mismatch", s
    if isinstance(e, TimeoutError) or "Aside MCP" in s or "disconnect" in s or "timeout" in s.lower():
        return "aside_unstable", s
    return "unknown", s


def run_check():
    """(ok, reason, msg). ok=True 면 세션 정상(에디터 접근 OK)."""
    from naver_publisher_aside import NaverBlogPublisherAside
    try:
        valid, msg = NaverBlogPublisherAside().check_session()
        return (True, "valid", msg) if valid else (False, "unknown", msg)
    except Exception as e:
        reason, msg = classify_exc(e)
        return False, reason, msg


def _alert_for(reason, msg):
    if not _should_alert(reason):
        log.info(f"알림 디듑(최근 {ALERT_DEDUP_HOURS}h 내 동일 사유) — 스킵: {reason}")
        return
    if reason == "login_required":
        slack("⚠️ *네이버 블로그 재로그인 필요*\n"
              "• Aside 브라우저(ridyservice 프로필)에 네이버 로그인창을 열어뒀습니다 — *그 창에서 로그인만* 하세요(터미널 명령 X).\n"
              "• 로그인 시 '로그인 상태 유지' 체크 + IP보안 OFF 권장 (세션 오래 유지).\n"
              "_keep-alive가 돌지만 네이버가 재인증을 요구한 상태입니다._")
    elif reason == "aside_unstable":
        slack("🟡 *네이버 봇(Aside) 일시 불안정*\n"
              "• Aside MCP가 재기동 후에도 응답하지 않습니다. *세션 만료는 아닙니다.*\n"
              "• 보통 자동복구되지만, 출고발행 직전이면 Aside 앱 상태를 한번 봐주세요.")
    elif reason == "draft_review":
        slack("🟡 *네이버 블로그 임시 저장글 확인 필요*\n"
              f"• Aside 에디터에 작성 중 글이 남아 있습니다. 먼저 확인/정리 후 발행하세요.\n• {msg}")
    elif reason == "account_mismatch":
        slack(f"⚠️ *네이버 글쓰기 대상 블로그 불일치*\n• {msg}")
    else:
        slack(f"⚠️ *네이버 세션 가드 — 알 수 없는 상태*\n• {msg}")
    _mark_alert(reason)


def main():
    log.info("=== 세션 가드 시작 ===")
    LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    lock_fh = LOCK_FILE.open("a")
    try:
        fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log.info("발행 진행 중(publisher.lock 점유) → 가드 스킵")
        return 0

    try:
        reason = msg = None
        for attempt in range(1, 4):
            if not ensure_aside():
                reason, msg = "aside_unstable", "Aside.app 기동 실패"
                log.warning(f"시도 {attempt}: Aside 기동 실패")
                if attempt == 2:
                    restart_aside()
                else:
                    time.sleep(5)
                continue

            ok, reason, msg = run_check()
            if ok:
                log.info(f"✅ 세션 정상(warming 완료): {msg}")
                st = _status()
                st["last_ok"] = datetime.now(timezone.utc).isoformat()
                _save_status(st)
                return 0

            log.warning(f"시도 {attempt} 실패: reason={reason} | {msg}")
            if reason != "aside_unstable":
                break  # login_required/draft/account/unknown — 재시도 무의미
            if attempt == 2:
                restart_aside()
            else:
                time.sleep(8)

        # 실패 확정 — 사유별 처리
        if reason == "login_required":
            log.warning("진짜 세션 만료 → Aside 앞으로 + 로그인창 오픈")
            subprocess.run(["open", "-a", "Aside", LOGIN_URL], capture_output=True)
        _alert_for(reason or "unknown", msg or "")
        return 2
    finally:
        try:
            fcntl.flock(lock_fh, fcntl.LOCK_UN)
            lock_fh.close()
        except Exception:
            pass
        log.info("=== 가드 종료 ===")


if __name__ == "__main__":
    sys.exit(main())
