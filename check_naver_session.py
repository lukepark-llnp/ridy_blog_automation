#!/usr/bin/env python3
"""(구) 네이버 세션 체크 → naver_session_guard 로 위임 (2026-10-20).

옛 체크는 Aside MCP 일시 먹통(재부팅 직후 등)을 "세션 만료"로 오분류해 가짜 알림을 보냈다.
세션 가드(naver_session_guard.py)는 Aside 기동보장·재시도·재기동·정확한 분류·keep-alive를 모두 한다.

기존 crontab(매일 09:00)이 이 파일을 호출하므로, crontab 을 비대화식으로 못 고치는 환경에서도
이 포워딩만으로 9시 실행이 가드로 바뀐다. (가드의 정규 스케줄은 LaunchAgent
`com.ridy.naver-session-guard` 가 06:40/10:30/18:30 에 돌린다.)
"""
import sys
from naver_session_guard import main

if __name__ == "__main__":
    sys.exit(main())
