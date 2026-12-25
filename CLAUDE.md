# ShuffleBoost Discord 코드 알림 봇

공개 Telegram 미리보기(`https://t.me/s/<TG_CHANNEL>`)를 폴링해 8자리 보너스 코드를 추출하고,
SQLite에 기록한 뒤 Discord 고정 패널(Components V2)과 DM으로 알리는 단일 프로세스 봇.
UI 문구, 로그, 문서는 한국어. 설치법, 환경변수, 명령어 목록은 README.md 참고.

## 명령

- 설치: `pip install -r requirements.txt` (Python 3.12~3.13)
- 테스트: `python -m unittest -v test_parser.py` (네트워크, 토큰 불필요)
- 실행: `python bot.py` (`.env`에 `DISCORD_TOKEN` 필요)

## 구조

코드는 전부 `bot.py`, 테스트는 전부 `test_parser.py`(파서 외의 테스트도 포함).

- 파싱: `parse_posts`, `CODE_RE`, `BONUS_RE`. 코드는 단독 줄의 대문자+숫자 혼합 8자. 후보가 2개 이상이면 버림.
- `Database`: 동기 sqlite3(WAL). 테이블은 `settings`, `processed_posts`, `codes`, `delivery_outbox`, `pending_links`, `user_preferences`.
- UI: `CodePanelView`(현재 패널), `CopyCodeButton`(DynamicItem), `PreferenceView`, `RecordPager`.
  `CodeView`는 예전 메시지의 버튼 호환용. `CodeDMView`는 DM 카드, `PreferenceModal`은 설정 팝업.
- `ShuffleBot`: 폴링, catch-up, 전송, DM 워커 3개.
- 파일 하단: 전역 `bot` 인스턴스와 슬래시 명령어 12개(모두 관리자 전용). 패널 버튼은 누구나 사용.

## 동작 흐름

1. `setup_hook`: DB/HTTP 세션, DM 워커, persistent view, 명령어 동기화, `poll` 시작.
2. `bootstrap`: 최초 실행이면 최신 글을 기준점(`last_post_id`)으로 저장. 이후 백그라운드 `backfill`(드랍 없음).
3. `poll`: 새 글 조회 -> `fetch_new_posts`가 기준점까지 페이지를 거슬러 수집 -> `store_posts`
   -> `deliver_ready_catchup` -> `send_code` -> `update_panel_message` -> `mark_sent` -> `dm_queue`.
4. 코드 없이 커뮤니티 링크만 있는 새 글은 `pending_links`에 쌓이고, 별도 루프 `resolve_links`가
   aiohttp로 페이지를 읽어 게시 날짜와 맞는 코드가 하나일 때만 `send_code`로 보낸다(24시간 후 포기).
   첫 시도에서 못 읽으면 관리자에게 `AdminLinkView` DM을 보내고, 입력된 코드는 `register_code`가 전송한다.
5. 조회 실패 시 지수 백오프(최대 900초, `Retry-After` 반영).

## 지켜야 할 규칙

- `last_post_id`는 전송이 모두 끝난 뒤에만 전진한다. 진행 상태는 settings의 `catchup_before_id`,
  `catchup_latest_id`, `catchup_ready_until`에 있어 재시작 후 이어진다.
- 중복 전송 방지는 `delivery_outbox`와 nonce `sb<post_id>`가 담당한다.
- 패널 메시지는 하나만 유지하고 수정한다(`panel_message_id`).
- 버튼 콜백은 DB 조회 전에 먼저 `defer`한다(테스트로 고정됨). 예외: 설정 팝업(modal)은 첫 응답으로만 열 수 있다.
- 패널 수정은 핑을 울리지 않으므로 역할 멘션은 `send_drop_alert`의 새 메시지로 보낸다. 이전 알림은 지운다(공지 채널 제외).
- 설정 팝업은 discord.py 2.7의 `RadioGroup`이 필요하며, 없으면 `PreferenceView`로 대체된다.
- DB 행을 화면에 쓸 때는 `post_from_row`로 변환한다(`benefit_url` -> `link`).
- 파일은 CRLF 줄바꿈이다(`bot.py`, `test_parser.py`, `README.md`). 바꾸지 않는다.
- 기존 메시지의 버튼이 동작하도록 `custom_id`(`shuffle:*`, `shuffle:v2:*`)를 바꾸지 않는다.
- 채널/역할 설정은 전역 값이라 사실상 서버 하나용이다.
- 일시정지 중 올라온 코드는 기록만 되고 재개 후에도 드랍되지 않는다.
- 2026-12 확인: 호스팅에서 `shufflecommunity.com`은 Cloudflare 보안 확인(403)에 막힌다. Chromium도 막히면 관리자 입력을 쓴다.
- 링크 페이지는 aiohttp로 먼저 읽고, 거부될 때만 Chromium(`fetch_browser_body`)을 켰다 끈다. 여유 메모리 600MB 미만이면 켜지 않는다.
  위장(stealth)이나 보안 확인 자동 풀이는 넣지 않는다.
- 늦게 확인된 링크 코드는 더 최신 코드의 패널을 덮어쓰지 않고 DM만 보낸다.
