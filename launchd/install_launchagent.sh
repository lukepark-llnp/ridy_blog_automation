#!/bin/bash
# 네이버 블로그 봇을 crontab @reboot → LaunchAgent 로 옮긴다 (2026-10-28).
# 왜: cron 으로 뜬 봇은 로그인 세션 밖이라 키체인의 agy 로그인 토큰을 못 읽어
#     AI 작문이 매번 실패했다("주제만 들어감"). LaunchAgent 는 로그인 세션 안에서 돈다.
#
# 하는 일:
#   1) plist 를 ~/Library/LaunchAgents 에 설치
#   2) 지금 cron 으로 떠 있는 봇(run_forever + bot.py) 종료
#   3) LaunchAgent 로 봇 시작
#   4) 같은 LaunchAgent 환경에서 agy 인증이 되는지 실제로 확인
# 되돌리기: launchctl bootout gui/$(id -u)/com.ridy.naver-blog-bot && rm ~/Library/LaunchAgents/com.ridy.naver-blog-bot.plist
#           (그 뒤 다음 재부팅 때 crontab @reboot 가 예전처럼 봇을 띄움)
set -uo pipefail

BOT_DIR="/Users/llnpbot/Ridy/naver_blog_automation"
LABEL="com.ridy.naver-blog-bot"
DST="$HOME/Library/LaunchAgents/$LABEL.plist"
UID_="$(id -u)"

echo "① plist 설치 → $DST"
cp "$BOT_DIR/launchd/$LABEL.plist" "$DST"
plutil -lint "$DST" || { echo "plist 오류 — 중단"; exit 1; }

echo "② cron 으로 떠 있는 기존 봇 종료 (dev 봇은 건드리지 않음)"
for pid in $(pgrep -f "$BOT_DIR/run_forever.sh|naver_blog_automation && nohup ./run_forever.sh|^/bin/bash ./run_forever.sh$"); do
  cwd="$(lsof -a -p "$pid" -d cwd -Fn 2>/dev/null | sed -n 's/^n//p')"
  case "$cwd" in *naver_blog_automation_dev*) continue ;; esac
  echo "   run_forever pid $pid ($cwd) 종료"; kill "$pid" 2>/dev/null
done
for pid in $(pgrep -f "Python bot.py"); do
  cwd="$(lsof -a -p "$pid" -d cwd -Fn 2>/dev/null | sed -n 's/^n//p')"
  [ "$cwd" = "$BOT_DIR" ] || [ "$cwd" = "/Users/llnpbot/ridy/naver_blog_automation" ] || continue
  echo "   bot.py pid $pid 종료"; kill "$pid" 2>/dev/null
done
sleep 3

echo "③ LaunchAgent 로 시작"
launchctl bootout "gui/$UID_/$LABEL" 2>/dev/null
launchctl bootstrap "gui/$UID_" "$DST"
sleep 6
launchctl print "gui/$UID_/$LABEL" | grep -E "^\s*(state|pid) =" | head -2
echo "   현재 prod bot.py 프로세스:"
for pid in $(pgrep -f "Python bot.py"); do
  cwd="$(lsof -a -p "$pid" -d cwd -Fn 2>/dev/null | sed -n 's/^n//p')"
  echo "     pid $pid  $cwd"
done

echo "④ LaunchAgent 환경에서 agy 인증 테스트 (최대 60초)"
TEST="com.ridy.agy-auth-test"; OUT="/tmp/agy-auth-test.out"; rm -f "$OUT"
cat > "/tmp/$TEST.plist" <<PL
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>Label</key><string>$TEST</string>
<key>ProgramArguments</key><array>
<string>/bin/bash</string><string>-c</string>
<string>cd /tmp &amp;&amp; /usr/bin/perl -e 'alarm 50; exec @ARGV' /Users/llnpbot/.local/bin/agy --model gemini-3.8-flash-high -p "OK 한 단어로만 답해" &lt;/dev/null &gt;$OUT 2&gt;&amp;1; echo "rc=\$?" &gt;&gt;$OUT</string>
</array>
<key>EnvironmentVariables</key><dict><key>HOME</key><string>$HOME</string><key>PATH</key><string>/usr/bin:/bin</string></dict>
<key>RunAtLoad</key><true/>
</dict></plist>
PL
launchctl bootout "gui/$UID_/$TEST" 2>/dev/null
launchctl bootstrap "gui/$UID_" "/tmp/$TEST.plist"
for i in $(seq 1 60); do grep -q "^rc=" "$OUT" 2>/dev/null && break; sleep 1; done
launchctl bootout "gui/$UID_/$TEST" 2>/dev/null; rm -f "/tmp/$TEST.plist"
tail -3 "$OUT"
if grep -q "^OK" "$OUT"; then echo "✅ agy 인증 OK — AI 작문 정상 작동 환경"; else echo "❌ agy 인증 실패 — 위 출력 확인"; fi
