# Aside 발행 운영

2026-10-18 전환 작업. 단일 ridyservice 블로그 / 출고 현황(categoryNo=28).

## 실행 구조

기존 `/출고발행` 폼과 스레드 사진 접수, 이미지 최적화·워터마크·구조 생성은 유지한다.
`bot.py`가 `naver_publisher_aside.NaverBlogPublisherAside`를 호출한다.
퍼블리셔는 설치된 Aside CLI를 stdio MCP로 실행하고 `repl` 도구로 실제 네이버 편집기를 조작한다.
브라우저 실행에 별도 LLM 호출이나 Codex 채팅 상시 실행은 필요 없다.
Selenium/Chrome 및 쿠키 JSON 재주입은 운영 발행 경로에서 사용하지 않는다.
기존 Chrome 프로필과 레거시 코드는 복구용으로 보존한다.

- 설정: `config.py`의 aside_executable, aside_host, aside_profile, naver_category_no
- CLI: `/Users/llnpbot/.local/bin/aside` (검증 버전 1.26.1015.732)
- Aside 프로필: `97e210bc-8f8e-4ef1-9e28-5dca05f5a321`
- 사용자 로그인된 macOS 세션과 Aside 실행 환경이 필요하다. 절전/로그아웃 시 발행 불가.
- 네이버 추가 인증은 Aside에서 처리한다. 세션 영구 유지가 보장되는 것은 아니다.
- 매일 세션 체크도 `check_naver_session.py`에서 Aside를 사용한다.
- 문구 생성 CLI 모델은 `CONTENT_CLI_MODEL`로 설정 가능하다. 현재 지원 확인 모델은 gemini-3.8-flash-high.

## 검증 및 중복 방지

`output/aside_jobs/<hash>/`에 구조화된 원고·이미지 경로·단계별 화면 텍스트·상태를 저장한다.
Slack 채널과 이벤트 timestamp가 작업 키다. 동일 키의 완료 작업은 기존 URL을 돌려준다.
최종 발행 버튼을 누르기 전에 commit_started를 기록한다. 이 이후 실패하면 자동 재발행을 금지한다.
확인 필요 상태에서는 원본 URL과 네이버 최근 글을 먼저 확인한다. state.json을 임의 삭제하여 재시도하지 않는다.
한 번에 한 발행만 처리하도록 파일 잠금을 사용한다.

본문·사진·링크 누락은 실패로 처리한다. 발행 성공은 대상 블로그의 숫자형 게시물 URL과 콘텐츠 확인이 필요하다.
기존 자동 복구 임시 글이 있으면 덮어쓰지 않고 확인을 요청한다.

접수 폼의 메모리 저장 방식은 이번 전환 범위에서 유지했다. 봇 재시작 전 대기 중인 폼이 없는지 확인한다.
다계정, 영구 접수 큐, 예약 발행은 후속 범위다.

## 점검 명령

프로젝트 디렉터리에서:

```sh
./venv/bin/python -m unittest discover -s tests
./venv/bin/python -c 'from check_naver_session import check_session; print(check_session())'
```

실제 게시물 생성·삭제 테스트는 명시적으로 아래 도구를 실행한다.
기존 성공 로그를 fixture로 사용하며, 테스트 표기 제목/본문을 넣어 발행하고 검증 뒤 해당 URL만 삭제한다.

```sh
./venv/bin/python tools/smoke_aside.py --publish-test --fixture logs/<성공기록>.json
```

`output/aside_migration/`에 발행 검증과 삭제 확인 결과를 남긴다.
테스트 삭제가 실패하면 기록된 URL의 테스트 글을 먼저 정리하고 추가 테스트를 중단한다.

## 재시작

기존 run_forever.sh 감시 프로세스를 재사용한다.
`lsof -a -p <pid> -d cwd`로 운영 디렉터리를 확인한 뒤 해당 bot.py PID만 종료하면 감시기가 재시작한다.
개발용 naver_blog_automation_dev의 별도 프로세스를 함께 종료하지 않는다.

## 작업 종료 시 브라우저 정리

발행 성공·실패 및 로그인 점검 종료 시 MCP 연결을 끊기 전에 해당 작업 REPL의 모든 탭을 닫는다.
페이지 열기 중 오류가 발생해도 세션에 등록된 탭을 정리하며, 닫기 실패는 한 번 더 시도하고 로그에 남긴다.
사용자가 연 탭이나 다른 작업의 창을 전체 종료하지 않는다. 로그인 프로필과 쿠키는 유지한다.
Aside 앱 자체는 다음 작업을 받을 수 있도록 유지하며, 자동화 페이지가 누적되지 않게 한다.
MCP/브라우저 강제 종료나 통신 단절 시에는 정리 실패 로그를 확인해야 한다.
