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
  `CodeView`는 예전 메시지의 버튼 호환용이며 `build_embed`는 현재 호출되지 않음.
- `ShuffleBot`: 폴링, catch-up, 전송, DM 워커 3개.
- 파일 하단: 전역 `bot` 인스턴스와 슬래시 명령어 10개(모두 관리자 전용). 패널 버튼은 누구나 사용.

## 동작 흐름

1. `setup_hook`: DB/HTTP 세션, DM 워커, persistent view, 명령어 동기화, `poll` 시작.
2. `bootstrap`: 최초 실행이면 최신 글을 기준점(`last_post_id`)으로 저장. 이후 백그라운드 `backfill`(드랍 없음).
3. `poll`: 새 글 조회 -> `fetch_new_posts`가 기준점까지 페이지를 거슬러 수집 -> `store_posts`
   -> `deliver_ready_catchup` -> `send_code` -> `update_panel_message` -> `mark_sent` -> `dm_queue`.
4. 코드 없이 커뮤니티 링크만 있는 새 글은 `pending_links`에 쌓이고, 별도 루프 `resolve_links`가
   aiohttp로 페이지를 읽어 게시 날짜와 맞는 코드가 하나일 때만 `send_code`로 보낸다(24시간 후 포기).
5. 조회 실패 시 지수 백오프(최대 900초, `Retry-After` 반영).

## 지켜야 할 규칙

- `last_post_id`는 전송이 모두 끝난 뒤에만 전진한다. 진행 상태는 settings의 `catchup_before_id`,
  `catchup_latest_id`, `catchup_ready_until`에 있어 재시작 후 이어진다.
- 중복 전송 방지는 `delivery_outbox`와 nonce `sb<post_id>`가 담당한다.
- 패널 메시지는 하나만 유지하고 수정한다(`panel_message_id`).
- 버튼 콜백은 DB 조회 전에 먼저 `defer`한다(테스트로 고정됨).
- 기존 메시지의 버튼이 동작하도록 `custom_id`(`shuffle:*`, `shuffle:v2:*`)를 바꾸지 않는다.
- 채널/역할 설정은 전역 값이라 사실상 서버 하나용이다.
- 일시정지 중 올라온 코드는 기록만 되고 재개 후에도 드랍되지 않는다.
- 링크 페이지는 aiohttp로만 읽는다. 브라우저 스크래핑은 호스팅 메모리 문제로 제거됐다.
- 늦게 확인된 링크 코드는 더 최신 코드의 패널을 덮어쓰지 않고 DM만 보낸다.

## 알려진 문제 (미수정, 고치면 여기서 삭제)

- 패널을 수정하는 방식이라, 최초 전송 이후에는 역할 멘션이 알림을 울리지 않는다(Discord는 메시지 수정 시 핑을 보내지 않음).
- `/패널`은 `benefit_url`을 `link`로 옮기지 않아 혜택 링크가 사라진다.
- `/기록 count:50`은 embed 설명 4096자 제한을 넘어 실패한다(약 42개부터).
- `/도움말`의 옵션명(`역할`, `생성`, `개수`, `페이지수`)이 실제(`role`, `create`, `count`, `pages`)와 다르다.
- `main()`의 토큰 자리표시자 검사 문자열이 `.env.example` 값과 다르다.
