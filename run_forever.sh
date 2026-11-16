#!/bin/bash

# 작업 디렉토리로 이동 (스크립트 위치 기준 자동 계산)
cd "$(dirname "$0")"

# LaunchAgent(com.ridy.naver-blog-bot)로 실행해야 한다 (2026-10-28).
# crontab @reboot 로 뜨면 로그인 세션 밖이라 키체인을 못 읽어 AI 작문(agy)이 항상 실패했다.
# crontab 의 옛 @reboot 줄은 macOS 권한창 때문에 못 지워서, LaunchAgent 가 설치된 뒤에는
# 여기서 cron 쪽 실행을 막는다(두 개 떠서 이중 발행 방지). 설치 전에는 기존대로 동작.
if [ "${RIDY_BOT_LAUNCHD:-}" != "1" ] && [ -f "$HOME/Library/LaunchAgents/com.ridy.naver-blog-bot.plist" ]; then
    echo "⛔ $(date) LaunchAgent 밖에서 실행 시도 — 종료. 재시작: launchctl kickstart -k gui/$(id -u)/com.ridy.naver-blog-bot"
    exit 0
fi

# 가상환경 활성화
source venv/bin/activate

echo "🚀 Bot monitoring started at $(date)"

while true; do
    echo "----------------------------------------"
    echo "🔄 Starting bot at $(date)"
    
    # 봇 실행 (로그는 bot_output.log에 누적)
    python bot.py >> bot_output.log 2>&1
    
    EXIT_CODE=$?
    echo "⚠️ Bot exited with code $EXIT_CODE at $(date)"
    
    # 잠시 대기 후 재시작 (너무 빠른 재시작 방지)
    echo "⏳ Restarting in 5 seconds..."
    sleep 5
done
