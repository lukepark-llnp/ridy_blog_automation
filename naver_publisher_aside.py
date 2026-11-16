"""Naver SmartEditor publisher using Aside's persistent-profile MCP REPL.

Uses the existing structured post elements; does not launch Selenium/Chrome,
export cookies, or call Naver's private write APIs.
"""
import base64
import fcntl
import hashlib
import json
import logging
import re
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

from aside_mcp import AsideMCP
from config import BASE_DIR, settings

log = logging.getLogger(__name__)
STATE_DIR = BASE_DIR / "output" / "aside_jobs"
# 발행 버튼을 누르기 전에 실패한 시각 — 다음 실행이 그때 생긴 자동저장 글만 골라 버리는 데 쓴다.
ABANDONED_FILE = STATE_DIR / "abandoned_draft.json"


class PublishNeedsReview(RuntimeError):
    """A commit may have happened. Never automatically publish another copy."""


# 이모지 한 덩어리(변형 선택자·ZWJ 결합 포함). SmartEditor 는 한글과 이모지를 한 번의
# insertText 로 넣으면 입력 버퍼를 마지막 이모지로 바꿔 버려 한글이 사라진다.
# 2026-11-13: 예전 정규식은 U+10000 이상(🏍️👇)만 잡아서, AI 문장의 기본 영역
# 이모지(❄️ U+2744·✨ U+2728·☀️ U+2600)가 한글과 섞여 문장이 "❄️" 하나로 바뀌었다
# → EDITOR_VERIFY_FAILED. 기본 영역 기호·딩뱃(U+2190~2BFF)까지 이모지로 떼어 넣는다.
_EMOJI_BASE = "[\U00010000-\U0010ffff\u2190-\u2bff\u3030\u303d\u3297\u3299]"
EMOJI_CHUNK = re.compile(
    "([0-9#*]\ufe0f?\u20e3|" + _EMOJI_BASE + "[\ufe0e\ufe0f\u20e3]?(?:\u200d" + _EMOJI_BASE + "[\ufe0e\ufe0f]?)*)")


def split_emoji(text):
    """한글/영문 덩어리와 이모지를 분리. 빈 조각과 떨어진 변형 선택자는 버리지 않는다."""
    return [c for c in EMOJI_CHUNK.split(text) if c]


def normalize(value):
    return re.sub(r"\s+", "", value.replace("\u200b", ""))


def valid_post_url(url, blog_id):
    parsed = urlparse(url)
    return (parsed.scheme == "https" and parsed.netloc == "blog.naver.com"
            and re.fullmatch(r"/" + re.escape(blog_id) + r"/\d+", parsed.path)
            is not None)


class NaverBlogPublisherAside:
    def __init__(self):
        self.blog_id = settings.naver_id
        self.blog_url = settings.naver_blog_url.rstrip("/")
        self.write_url = (self.blog_url + "?Redirect=Write&categoryNo="
                          + settings.naver_category_no)
        self.client = None
        self.state = {}
        self.job_dir = None
        self.step = 0

    def _save(self, **values):
        self.state.update(values)
        temporary = self.job_dir / "state.tmp"
        temporary.write_text(json.dumps(self.state, ensure_ascii=False, indent=2))
        temporary.replace(self.job_dir / "state.json")

    def _js(self, code):
        return self.client.repl(code)

    def _json(self, expression):
        output = self._js('console.log("RIDY_JSON:" + JSON.stringify(' + expression + '))')
        for line in output.splitlines():
            if line.startswith("RIDY_JSON:"):
                return json.loads(line[len("RIDY_JSON:"):])
        raise RuntimeError("Aside returned no structured result")

    def _snapshot(self, name):
        text = self._js("console.log((await snapshot(bp)).tree)")
        self.step += 1
        if self.job_dir:
            (self.job_dir / ("%03d-%s.txt" % (self.step, name))).write_text(text)
        return text

    def _open_editor(self):
        self._js("var bp = await openTab(" + json.dumps(self.write_url) + ");")
        tree = self._snapshot("editor-open")
        if "nid.naver.com" in tree:
            raise RuntimeError("LOGIN_REQUIRED: Aside에서 네이버 로그인 후 다시 실행하세요")
        self._js('var fr = bp.frameLocator("#mainFrame");')
        source = self._json('await bp.locator("#mainFrame").getAttribute("src")')
        from urllib.parse import parse_qs
        if parse_qs(urlparse(source).query).get("blogId") != [self.blog_id]:
            raise RuntimeError("ACCOUNT_MISMATCH: 글쓰기 대상 블로그가 다릅니다")
        if 'button "닫기"' in tree and 'heading "도움말"' in tree:
            self._js('await fr.getByRole("button", {name:"닫기",exact:true}).click();')
            self._snapshot("help-closed")
        # Do not silently overwrite an existing auto-recovered draft.
        # 단, 봇 자신이 직전에 실패하며 남긴 자동저장(시각이 맞을 때)만은 버린다 —
        # 안 그러면 실패 1번이 다음 요청까지 DRAFT_REVIEW_REQUIRED 로 막는다(2026-11-16).
        if '작성 중인 글' in tree or '작성하던 글' in tree:
            if self._is_own_abandoned_draft(tree):
                self._js('await bp.getByRole("button", {name: "취소", exact: true}).click();')
                self._snapshot("own-draft-discarded")
                log.info("봇이 남긴 임시 자동저장 글을 버림")
                ABANDONED_FILE.unlink(missing_ok=True)
            else:
                raise RuntimeError("DRAFT_REVIEW_REQUIRED: 기존 임시 글을 먼저 확인하세요")

    @staticmethod
    def _is_own_abandoned_draft(tree):
        """복구 창의 「N일 오전/오후 H시 M분」이 봇의 마지막 발행 전 실패 시각과 20분 안이면 True."""
        m = re.search(r"(\d+)일 (오전|오후) (\d+)시 (\d+)분", tree)
        if not m or not ABANDONED_FILE.exists():
            return False
        try:
            failed_at = datetime.fromtimestamp(json.loads(ABANDONED_FILE.read_text())["at"])
        except Exception:
            return False
        day, ampm, hour, minute = int(m.group(1)), m.group(2), int(m.group(3)) % 12, int(m.group(4))
        hour += 12 if ampm == "오후" else 0
        if day != failed_at.day:
            return False
        draft_at = failed_at.replace(hour=hour, minute=minute, second=0, microsecond=0)
        return abs((failed_at - draft_at).total_seconds()) <= 20 * 60

    def _focus_tail(self):
        # SmartEditor's hidden input buffer ignores Home/End in Aside. Move
        # through the visible last paragraph using real arrow key events.
        # 2026-11-16: 문단 가운데를 클릭하면 링크 경계에서 ArrowRight 가 먹혀 캐럿이 끝까지
        # 못 갔고, 이어지는 Enter 가 링크 문구를 쪼갰다("PAYOUT 바로가 / 기"). 문단 오른쪽
        # 아래 끝을 직접 클릭해 캐럿을 끝에 두고, 남는 ArrowRight 는 보험으로만 둔다.
        self._js('var tail = fr.locator(".se-component.se-text .se-text-paragraph").last();'
                 'var box = await tail.boundingBox();'
                 'await tail.click({position: {x: Math.max(1, box.width - 2), y: Math.max(1, box.height - 2)}});'
                 'var tailLength = (await tail.innerText()).length;'
                 'for(var i=0;i<=tailLength+1;i++) await bp.keyboard.press("ArrowRight");')

    # 현재(마지막) 문단의 실제 글자. 빈 문단엔 안내문 span.se-placeholder
    # ("글감과 함께 나의 일상을 기록해보세요!")가 들어 있어 innerText 에 섞이므로 뺀다.
    _TAIL_TEXT = ('(await fr.locator(".se-component.se-text .se-text-paragraph").last()'
                  '.evaluate(e => { const c = e.cloneNode(true);'
                  ' c.querySelectorAll(".se-placeholder").forEach(x => x.remove());'
                  ' return c.innerText; }))')

    def _tail_text(self):
        return self._json(self._TAIL_TEXT)

    def _wait_tail(self, expected, timeout_ms=3000):
        """현재 문단이 expected 와 같아질 때까지(공백 무시) 기다린다. 맞으면 True."""
        want = json.dumps(normalize(expected))
        return self._json(
            '(await (async () => { for (let i = 0; i < ' + str(timeout_ms // 75) + '; i++) {'
            ' const t = ' + self._TAIL_TEXT + '.replace(/[\\s\\u200b]/g, "");'
            ' if (t === ' + want + ') return true;'
            ' await new Promise(r => setTimeout(r, 75)); } return false; })())')

    def _type_committed(self, text):
        """덩어리(한글·이모지)마다 넣고, 에디터에 실제로 들어간 걸 확인한 뒤 다음으로.

        2026-11-16 실측: 덩어리를 쉬지 않고 연달아 넣으면 SmartEditor 가 직전 입력을
        확정하기 전에 다음 이모지가 덮어써서 한글 덩어리나 이모지가 사라졌다
        (같은 줄 6회 중 3회 실패 → EDITOR_VERIFY_FAILED). 확인하며 넣으면 이 경쟁이 없다.
        안 들어간 덩어리는 한 번 더 넣고, 그래도 다르면 발행 전에 멈춘다.
        """
        base = self._tail_text()
        typed = ""
        for chunk in split_emoji(text):
            before = base + typed
            typed += chunk
            self._js("await bp.keyboard.insertText(" + json.dumps(chunk) + ");"
                     'await bp.keyboard.press("ArrowRight");')
            if self._wait_tail(base + typed):
                continue
            current = self._tail_text()
            if normalize(current) == normalize(before):  # 통째로 안 들어감 → 한 번 더
                self._js("await bp.keyboard.insertText(" + json.dumps(chunk) + ");"
                         'await bp.keyboard.press("ArrowRight");')
                if self._wait_tail(base + typed):
                    continue
                current = self._tail_text()
            raise RuntimeError("EDITOR_INPUT_LOST: 입력 확인 실패, 발행하지 않았습니다 "
                               "(기대 끝부분 %r / 실제 끝부분 %r)" % ((base + typed)[-30:], current[-30:]))

    def _text(self, value, bold=False, align="center"):
        self._focus_tail()
        if align == "center":
            self._js('await fr.locator("button[data-name=align-drop-down-with-justify]").click();')
            self._snapshot("alignment-menu")
            self._js('await fr.locator("button[data-value=center]").click();')
        if bold:
            self._js('await fr.locator("button[data-name=bold]").click();')
        for index, line in enumerate(value.split("\n")):
            if index:
                self._js('await bp.keyboard.press("Enter");')
            if line:
                # 한글과 이모지를 한 번에 넣으면 에디터가 이모지만 남긴다 → 덩어리별로,
                # 들어간 걸 확인하며 넣는다(_type_committed).
                self._type_committed(line)
        if bold:
            self._js('await fr.locator("button[data-name=bold]").click();')
        self._js('await bp.keyboard.press("Enter");')
        self._snapshot("text-added")

    def _last_paras(self, k=2):
        """마지막 k개 문단의 실제 글자(안내문 제외)와 그 안의 링크 주소."""
        return self._json(
            'await fr.locator(".se-component.se-text .se-text-paragraph").evaluateAll(es => es.slice(-'
            + str(k) + ').map(e => { const c = e.cloneNode(true);'
            ' c.querySelectorAll(".se-placeholder").forEach(x => x.remove());'
            ' return {text: c.innerText, hrefs: [...e.querySelectorAll(".se-link")].map(s => s.dataset.href)}; }))')

    def _link(self, label, url):
        """링크 한 줄 넣기 + 결과 확인·자가 복구 (2026-11-16).

        사진 10장이 들어간 무거운 화면에선 링크 팝업이 닫히는 동안 포커스가 늦게 돌아와,
        선택 해제(ArrowRight)가 무시된 채 Enter 가 눌려 문구가 통째로 지워지거나("서비스센터
        가입 문의" 소실) 중간에서 쪼개졌다("RIDY 바로 가 / 기"). 대기만으론 확실히 못 막으므로
        Enter 뒤 결과를 직접 보고 고친다.
        """
        for attempt in range(2):
            self._focus_tail()
            self._link_once(label, url)
            for _ in range(2):
                prev, last = self._last_paras(2)
                if (normalize(prev["text"]) == normalize(label) and url in prev["hrefs"]
                        and not normalize(last["text"])):
                    return
                if normalize(last["text"]) and normalize(prev["text"] + last["text"]) == normalize(label):
                    # 중간에서 쪼개짐 → 합치고 문구 끝으로 가서 다시 줄바꿈
                    log.warning("링크 줄 쪼개짐 복구: %r / %r", prev["text"], last["text"])
                    self._js('await bp.keyboard.press("Backspace");'
                             'var n = [...new Intl.Segmenter().segment(' + json.dumps(last["text"]) + ')].length;'
                             'for (var i = 0; i < n; i++) await bp.keyboard.press("ArrowRight");'
                             'await bp.keyboard.press("Enter");')
                    continue
                break
            prev, last = self._last_paras(2)
            if not normalize(prev["text"]) and not normalize(last["text"]):
                # 문구가 통째로 지워짐 → 남은 빈 줄 하나 지우고 처음부터 다시
                log.warning("링크 문구 소실 복구(%d회차): %r", attempt + 1, label)
                self._js('await bp.keyboard.press("Backspace");')
                continue
            break
        prev, last = self._last_paras(2)
        raise RuntimeError("EDITOR_INPUT_LOST: 링크 줄 확인 실패, 발행하지 않았습니다 "
                           "(%r → %r / %r)" % (label, prev["text"][-20:], last["text"][-20:]))

    def _link_once(self, label, url):
        # SmartEditor 는 insertText 를 조합(IME) 버퍼에 담고, ArrowRight 로 커밋해야
        # 캐럿이 글자 밖으로 나간다(_text 가 청크마다 ArrowRight 하는 이유).
        # 이전 _link 는 커밋 없이 Shift+ArrowLeft 로 역선택해서 선택 범위가 밀렸고
        # (예: "가입 문의" → "입 문의"), 링크 라벨이 잘렸다.
        # → _text 와 동일하게 청크별로 커밋한 뒤 역선택한다.
        self._type_committed(label)
        # Shift+ArrowLeft 는 화면상 글자(그래핌) 단위로 움직인다. "🏍️"(코드포인트 2개)를
        # len() 으로 세면 한 칸 더 선택되므로 Intl.Segmenter 로 센다.
        self._js('var n = [...new Intl.Segmenter().segment(' + json.dumps(label) + ')].length;'
                 'for(var i=0;i<n;i++) await bp.keyboard.press("Shift+ArrowLeft");'
                 'await fr.locator("button[data-name=text-link]").click();')
        self._snapshot("link-menu")
        self._js('await fr.locator("input[placeholder*=URL]").fill(' + json.dumps(url) + ');'
                 'await fr.getByRole("button",{name:"링크 입력",exact:true}).click();')
        self._snapshot("link-added")
        # 링크를 건 직후엔 문구가 선택돼 있다. 팝업이 완전히 닫힌 뒤 ArrowRight 한 번으로
        # 선택만 풀면 캐럿이 정확히 문구 끝에 놓인다. 2026-11-16 실측(링크 12줄):
        # 문단 재클릭(_focus_tail) 후 Enter = 7/12 온전, 이 방식 = 12/12.
        # 팝업이 닫히고 포커스가 에디터 입력 버퍼(iframe)로 돌아온 뒤에 선택을 푼다.
        self._js('await fr.locator("input[placeholder*=URL]").waitFor({state: "hidden", timeout: 5000})'
                 '.catch(() => {});'
                 'for (let i = 0; i < 40; i++) { const tag = await fr.locator("body").evaluate('
                 '() => document.activeElement && document.activeElement.tagName);'
                 ' if (tag === "IFRAME") break; await new Promise(r => setTimeout(r, 75)); }'
                 'await new Promise(r => setTimeout(r, 200));')
        self._js('await bp.keyboard.press("ArrowRight");')
        self._js('await bp.keyboard.press("Enter");')

    def _images(self, paths, expected_total):
        names = []
        for index, image in enumerate(paths):
            name = "./uploads/" + hashlib.sha256(str(image).encode()).hexdigest()[:12] + image.suffix
            payload = base64.b64encode(image.read_bytes()).decode("ascii")
            self._js('await fs.mkdir("./uploads",{recursive:true}); await fs.writeFile('
                     + json.dumps(name) + ',Buffer.from(' + json.dumps(payload) + ',"base64"));')
            names.append(name)
        self._focus_tail()
        self._js('var uploadPromise = bp.waitForEvent("filechooser");'
                 'await fr.locator("button.se-image-toolbar-button").click();'
                 'var uploadChooser = await uploadPromise;'
                 'await uploadChooser.setFiles(' + json.dumps(names) + ');')
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            tree = self._snapshot("upload")
            if 'button "콜라주"' in tree:
                self._js('await fr.getByRole("button",{name:"콜라주",exact:true}).click();')
                continue
            # SmartEditor replaces off-screen images with SVG placeholders.
            # Previously verified groups must not be mistaken for failed uploads.
            stats = self._json('await fr.locator("article img").evaluateAll(es=>({count:es.length,'
                               'ready:es.slice(-' + str(len(paths)) + ').every(e=>e.complete && e.naturalWidth>0 && /^https:/.test(e.src))}))')
            if stats["count"] == expected_total and stats["ready"] and "전송중" not in tree:
                return
            if "오류" in tree and "전송" in tree:
                raise RuntimeError("IMAGE_UPLOAD_FAILED: 네이버 사진 전송 오류")
            time.sleep(1)
        raise RuntimeError("IMAGE_UPLOAD_TIMEOUT: 사진 업로드가 완료되지 않았습니다")

    def _verify(self, title, text_parts, expected_images, links):
        tree = self._snapshot("published")
        current = self._json("bp.url()")
        if not valid_post_url(current, self.blog_id):
            raise PublishNeedsReview("PUBLISH_UNCERTAIN: 게시물 URL을 확인하지 못했습니다")
        # Store URL before further verification, so a verification error cannot
        # lose the reference to a post that already exists.
        self._save(url=current)
        body = self._json('await fr.locator("body").innerText()')
        missing = [s for s in [title] + text_parts if normalize(s) not in normalize(body)]
        images = self._json('await fr.locator(".se-main-container img").evaluateAll(es=>'
                            'es.map(e=>({src:e.getAttribute("data-lazy-src") || e.src,alt:e.alt})))')
        hrefs = self._json('await fr.locator(".se-main-container a").evaluateAll(es=>es.map(e=>e.href))')
        if missing or len(images) != expected_images or any(url not in hrefs for url in links):
            raise PublishNeedsReview("PUBLISH_VERIFY_FAILED: 게시됨. 본문/사진/링크 검증 필요: " + current)
        self._save(status="published", image_count=len(images), verified=True)
        return current

    def publish(self, title, html_content, images, footer_images=None, data=None,
                tags=None, job_key=None, visibility="전체공개"):
        if not isinstance(data, list) or not data:
            raise ValueError("Structured content elements are required")
        if visibility not in ("전체공개", "비공개"):
            raise ValueError("Unsupported visibility")
        all_images = [Path(p).resolve() for p in list(images) + list(footer_images or [])]
        if any(not p.is_file() for p in all_images):
            raise ValueError("One or more image files are missing")
        key = hashlib.sha256((job_key or json.dumps([title, data, [str(p) for p in all_images]],
                                                  ensure_ascii=False)).encode()).hexdigest()
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        with (STATE_DIR / "publisher.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.job_dir = STATE_DIR / key
            self.job_dir.mkdir(exist_ok=True)
            state_file = self.job_dir / "state.json"
            self.state = json.loads(state_file.read_text()) if state_file.exists() else {}
            if self.state.get("status") == "published":
                return self.state["url"]
            if self.state.get("commit_started"):
                raise PublishNeedsReview("PUBLISH_UNCERTAIN: 중복 방지를 위해 재발행 중지. "
                                         + self.state.get("url", str(state_file)))
            self._save(status="preparing", title=title, job_key=job_key,
                       manifest={"elements": data, "images": [str(p) for p in all_images],
                                 "tags": tags or [], "visibility": visibility})
            text_parts, links = [], []
            count = 0
            with AsideMCP(settings.aside_executable, settings.aside_profile,
                          settings.aside_host) as self.client:
                try:
                    self._open_editor()
                    self._js('await fr.locator(".se-title-text").click();'
                             'await bp.keyboard.insertText(' + json.dumps(title) + ');')
                    self._snapshot("title")
                    for element in data:
                        kind = element["type"]
                        log.info("Aside 작성: %s", kind)
                        if kind in ("text", "list"):
                            value = (element.get("content", "") if kind == "text" else
                                     "\n".join("• " + s for s in element["items"]))
                            self._text(value, element.get("bold", False), element.get("align", "center"))
                            text_parts.append(value)
                        elif kind == "divider":
                            self._focus_tail()
                            self._js('await fr.locator("button.se-insert-horizontal-line-default-toolbar-button").click();')
                            self._snapshot("divider")
                        elif kind == "image_group":
                            group = [all_images[i] for i in element["indices"]]
                            count += len(group)
                            self._images(group, count)
                        elif kind == "link":
                            self._link(element["text"], element["url"])
                            text_parts.append(element["text"])
                            links.append(element["url"])
                        else:
                            raise ValueError("Unsupported content type: " + kind)
                    editor = self._json('await fr.locator("article").innerText()')
                    lost = [s for s in [title] + text_parts if normalize(s) not in normalize(editor)]
                    if lost:
                        # 어느 부분이 빠졌는지 남긴다 — 예전엔 메시지만 있어서 원인 추적이 안 됐다.
                        (self.job_dir / "editor-verify-article.txt").write_text(editor)
                        log.error("EDITOR_VERIFY lost=%r", [s[:80] for s in lost])
                        raise RuntimeError("EDITOR_VERIFY_FAILED: 본문 누락, 발행하지 않았습니다 "
                                           + repr(lost[0][:40]))
                    # 문서 전체를 붙여 비교하면 줄이 쪼개져도("PAYOUT 바로가 / 기") 통과한다.
                    # 각 줄·링크 문구가 한 문단 안에 온전히 있는지 따로 본다(2026-11-16).
                    paras = [normalize(p) for p in self._json(
                        'await fr.locator(".se-component.se-text .se-text-paragraph")'
                        '.evaluateAll(es => es.map(e => e.innerText))')]
                    lines = [l for s in text_parts for l in s.split("\n") if normalize(l)]
                    broken = [l for l in lines if not any(normalize(l) in p for p in paras)]
                    if broken:
                        raise RuntimeError("EDITOR_VERIFY_FAILED: 줄이 쪼개짐, 발행하지 않았습니다 "
                                           + repr(broken[0][:40]))
                    self._js('await fr.getByRole("button",{name:"발행",exact:true}).click();')
                    self._snapshot("publish-options")
                    category = self._json('await fr.getByRole("button",{name:"카테고리 목록 버튼"}).innerText()')
                    if settings.naver_blog_category not in category:
                        raise RuntimeError("CATEGORY_MISMATCH: 카테고리를 확인하세요")
                    self._js('await fr.locator("label").filter({hasText:/^' + visibility + '$/}).click();')
                    for tag in list(dict.fromkeys(t.lstrip("#") for t in (tags or [])))[:30]:
                        self._js('await fr.getByRole("combobox",{name:"태그 입력 (최대 30개)"}).fill('
                                 + json.dumps(tag) + '); await fr.getByRole("combobox",'
                                 '{name:"태그 입력 (최대 30개)"}).press("Enter");')
                    self._snapshot("ready-to-publish")
                    self._save(status="publishing", commit_started=True)
                    self._js('await fr.getByRole("button",{name:"발행",exact:true}).last().click();')
                    deadline = time.monotonic() + 90
                    while time.monotonic() < deadline:
                        self._snapshot("publish-wait")
                        url = self._json("bp.url()")
                        if valid_post_url(url, self.blog_id):
                            return self._verify(title, text_parts, count, links)
                        time.sleep(1)
                    raise PublishNeedsReview("PUBLISH_UNCERTAIN: 발행 결과 확인 필요")
                except Exception as exc:
                    self._save(status="needs_review" if self.state.get("commit_started") else "failed",
                               error=str(exc))
                    if not self.state.get("commit_started"):
                        ABANDONED_FILE.write_text(json.dumps({"at": time.time(), "job": key}))
                    if self.state.get("commit_started") and not isinstance(exc, PublishNeedsReview):
                        raise PublishNeedsReview("PUBLISH_UNCERTAIN: " + str(exc)) from exc
                    raise

    def check_session(self):
        with AsideMCP(settings.aside_executable, settings.aside_profile,
                      settings.aside_host) as self.client:
            self._open_editor()
            return True, "Aside 로그인 및 대상 블로그 글쓰기 확인"
