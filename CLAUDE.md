# ShuffleBoost Discord 코드 알림 봇

공개 Telegram 미리보기(`https://t.me/s/<TG_CHANNEL>`)를 폴링해 8자리 보너스 코드를 추출하고,
SQLite에 기록한 뒤 Discord 고정 패널(Components V2)과 DM으로 알리는 단일 프로세스 봇.
UI 문구, 로그, 문서는 한국어. 설치법은 README.md 참고. README에는 사용자 요청으로 코드 알림 기능을 적지 않는다(환경변수는 `.env.example`).

## 명령

- 설치: `pip install -r requirements.txt` (Python 3.12~3.13)
- 테스트: `python -m unittest -v test_parser.py test_safety.py` (네트워크, 토큰 불필요)
- 실행: `python bot.py` (`.env`에 `DISCORD_TOKEN` 필요)

## 구조

코드 알림은 전부 `bot.py`, 테스트는 `test_parser.py`(파서 외의 테스트도 포함).
안전감시단 도우미는 `safety.py`와 `test_safety.py`. `bot.py`의 `on_message`가 DM을 넘긴다.

- 파싱: `parse_posts`, `CODE_RE`, `BONUS_RE`. 코드는 단독 줄의 대문자+숫자 혼합 8자. 후보가 2개 이상이면 버림.
- `Database`: 동기 sqlite3(WAL). 테이블은 `settings`, `processed_posts`, `codes`, `delivery_outbox`, `pending_links`, `user_preferences`.
- UI: `CodePanelView`(현재 패널), `CopyCodeButton`(DynamicItem), `PreferenceView`, `RecordPager`.
  `CodeView`는 예전 메시지의 버튼 호환용. `CodeDMView`는 DM 카드, `PreferenceModal`은 설정 팝업.
- `ShuffleBot`: 폴링, catch-up, 전송, DM 워커 3개.
- 파일 하단: 전역 `bot` 인스턴스와 슬래시 명령어 15개(`/안전일지`, `/업무일지`, `/그레이존` 외에는 관리자 전용). 패널 버튼은 누구나 사용.

## 동작 흐름

1. `setup_hook`: DB/HTTP 세션, DM 워커, persistent view, 명령어 동기화, `poll` 시작.
2. `bootstrap`: 최초 실행이면 최신 글을 기준점(`last_post_id`)으로 저장. 이후 백그라운드 `backfill`(드랍 없음).
3. `poll`: 새 글 조회 -> `fetch_new_posts`가 기준점까지 페이지를 거슬러 수집 -> `store_posts`
   -> `deliver_ready_catchup` -> `send_code` -> `update_panel_message` -> `mark_sent` -> `dm_queue`.
4. 코드 없이 커뮤니티 링크만 있는 새 글은 `pending_links`에 쌓이고, 별도 루프 `resolve_links`가 관리자에게
   `AdminLinkView` DM을 한 번 보낸다(24시간 후 포기). 입력된 코드는 `register_code`가 `send_code`로 전송하고,
   전송 실패 시 `resolve_links`가 재시도한다.
5. 조회 실패 시 지수 백오프(최대 900초, `Retry-After` 반영).

## 지켜야 할 규칙

- `last_post_id`는 전송이 모두 끝난 뒤에만 전진한다. 진행 상태는 settings의 `catchup_before_id`,
  `catchup_latest_id`, `catchup_ready_until`에 있어 재시작 후 이어진다.
- 중복 전송 방지는 `delivery_outbox`와 nonce `sb<post_id>`가 담당한다.
- 코드 알림 전체는 settings의 `code_enabled`로 켜고 끈다(`/코드알림` 또는 관리자 DM `코드알림 켜기`/`끄기`, 값이 없으면 꺼짐). 꺼지면 `poll`과 `resolve_links`를 멈추고
  `CODE_COMMANDS`(`/코드알림` 포함)를 숨긴다. 다시 켤 때 기준점을 지워 밀린 코드를 보내지 않는다. `refresh_panel`은 업무 기록 정리도 하므로 멈추지 않는다.
- 패널 메시지는 하나만 유지하고 수정한다(`panel_message_id`).
- 버튼 콜백은 DB 조회 전에 먼저 `defer`한다(테스트로 고정됨). 예외: 설정 팝업(modal)은 첫 응답으로만 열 수 있다.
- 패널 수정은 핑을 울리지 않으므로 역할 멘션은 `send_drop_alert`의 새 메시지로 보낸다. 이전 알림은 지운다(공지 채널 제외).
- 설정 팝업은 discord.py 2.7의 `RadioGroup`이 필요하며, 없으면 `PreferenceView`로 대체된다.
- DB 행을 화면에 쓸 때는 `post_from_row`로 변환한다(`benefit_url` -> `link`).
- 파일은 CRLF 줄바꿈이다(`bot.py`, `test_parser.py`, `README.md`). 바꾸지 않는다.
- 기존 메시지의 버튼이 동작하도록 `custom_id`(`shuffle:*`, `shuffle:v2:*`)를 바꾸지 않는다.
- 채널/역할 설정은 전역 값이라 사실상 서버 하나용이다.
- 일시정지 중 올라온 코드는 기록만 되고 재개 후에도 드랍되지 않는다.
- 링크 페이지는 자동으로 읽지 않는다. 2026-12에 호스팅에서 시험한 결과 `shufflecommunity.com`은 aiohttp와
  Chromium 모두 Cloudflare 보안 확인에 막혔고, 호스팅 여유 메모리도 약 170MB뿐이다. 다시 넣지 않는다.
- 메모리 절약을 위해 인텐트는 `guilds`와 `dm_messages`만 쓰고 메시지 캐시는 끈다.
- discord.py 2.7.1은 첫 연결이 실패하면 `self.ws`가 None이라 죽는다. `ShuffleBot.connect`가 다시 연결하므로 지우지 않는다.
- 켜기 전에 `startup.py`가 토큰(호스팅 설정, .env 순서)과 남은 접속 횟수를 점검하고 원인을 한국어로 콘솔에 남긴다. 디스코드가 막으면 꺼지지 않고 기다린다. 토큰 값은 로그에 적지 않는다.
- 명령어 등록(`sync_commands`)은 접속을 막지 않게 따로 돌린다. 재시작이 잦으면 디스코드가 등록을 오래 미뤄, 기다리면 오프라인으로 멈춘다.
- 늦게 확인된 링크 코드는 더 최신 코드의 패널을 덮어쓰지 않고 DM만 보낸다.

## 안전감시단 도우미

- 사용자의 실제 업무용이다. `SYSTEM_PROMPT` 1~7장은 사용자가 준 원문이므로 임의로 고치지 않는다. 8장은 Discord 대화용 보충, 9장은 사용자가 준 문체 예시(조치결과는 사용자 요청으로 14장에 맞게 고침), 10장은 전문가 보완, 11장은 건수와 추천, 12장은 고정 끝맺음과 전문 용어, 13장은 금지 항목 돌려 쓰기, 14장은 말이 되는 조치결과다. 조치결과에 "~ 방법에 대해"를 반복하지 않고 "~하도록"으로 구체적으로 쓴다(예시와 `safety_checks.py`의 `method`도 같다).
- 전문가 보완(💡)은 AI의 의견이므로 점검내용, 조치결과, 카톡 양식과 섞지 않는다.
- 건수는 AI가 쓴 값 대신 `parse_entries`가 센 값(`safety_entries`)을 보여 준다. 아침 주제(`DAILY_THEMES`)는 AI를 부르지 않는다.
- AI 출력은 `■ N번` 형식 그대로 두고, 화면 모양(제목, 항목, 순서)은 `split_reply`가 만든다. 복사용 글은 `copy_parts`가 기호를 뺀다.
- 사실을 지어내지 않는 것이 최우선이다. 반드시 지켜야 할 규칙(전화번호, 재해유형, 금지어)은 `review_output`이 코드로 다시 검사한다.
- 업무 내용은 당일 기록만 DB에 두고(완성된 일지 문구만 `safety_entries`에 90일), 사진은 저장하지 않으며, 로그에 내용을 남기지 않는다.
- `anthropic`은 메모리를 약 60MB 쓰므로 처음 사용할 때만 import한다.
- 같은 날 중복은 지우지 않고 `duplicate_of`로 표시해 일지와 건수에서 뺀다. 층, 열, 수량, 방향이 다르면 다른 건이다(`same_finding`).
- 업무일지함(`JournalView`, `JournalDayView`)은 본인 기록만 보여 준다. 삭제는 항상 `ConfirmView`로 다시 묻는다.
- 지난 날짜 메모(`split_date`)는 오늘 대화 대신 그날 저장된 일지를 문맥으로 보낸다. 버튼으로 고친 내용은 `remember_edit`가 오늘 대화에 남겨 AI가 알게 한다.
- "개선 상태 확인"은 사용자가 직접 확인했다고 고른 건에만 넣는다.
- 보호구 건수와 이름 검사는 단어로 추정하므로 경고만 하고 문구를 바꾸지 않는다.
- 옛 메시지의 선택 메뉴는 `JournalRestoreView`가 되살린다. `custom_id`(`safety:v1:*`)를 바꾸지 않는다.
- PDF는 `safety_pdf.py`를 별도 프로세스로 실행해 만든다. 메모리를 약 50MB 쓰므로 봇 안에서 import하지 않는다.
- AI 모델과 가격은 `AI_MODELS`에 있고, 선택은 settings의 `safety_model`에 저장한다. Haiku 5.5는 서버 `fallbacks`를 지원하지 않는다. 가격이 바뀌면 함께 고친다.
- 업체별 담당자(`safety_contacts`)는 사용자가 직접 입력한 이름만 기억하고, 자동으로 넣으면 반드시 알린다. 저장된 이름을 힌트로 AI에 보내지 않는다(`contact_hint`는 칸 이름만 보낸다). 위반자는 기억하지 않는다.
- 호스팅이 재시작 때 DB를 지울 수 있어, 사용자별 기록을 DM의 `journal_backup.json` 메시지 하나에 보관한다(`sync_backup`, 답변 직후와 10초마다, 바뀐 것이 있을 때만). 되살리기 확인이 성공하기 전에는 절대 올리지 않는다(빈 DB가 보관 파일을 덮어쓰지 않게). `safety_entries`에 열을 추가하면 `BACKUP_ENTRY_FIELDS`도 고치고 옛 파일을 읽을 수 있게 한다.
- 점검내용은 "확인", 조치결과는 "지도 및 조언"으로 끝나는 것이 사용자의 고정 규칙이다. `fix_inspection`/`fix_action`이 AI 답변, 직접 수정, 저장된 일지에 모두 적용한다. 개선 확인은 조치결과 앞에 "개선 상태 확인 및"으로 붙인다.
- 전문 용어로 바꾼 표현은 "🔧 표현 변경" 칸으로 반드시 알린다(`format_changes`). 사실은 바꾸지 않는다.
- 사용자는 새 기능마다 휴대폰에서 한눈에 보이는 깔끔한 화면과 오류 없는 동작을 원한다. 화면 문구는 짧게, 항목별로 나눈다.
- 사용자의 현장은 카메라 사용이 금지되어 있다. 입력은 글, 카톡 양식, 양식 캡처뿐이다. 현장 사진이 필요한 기능이나 촬영을 권하는 문구를 넣지 않는다.
- 대원(`safety_members`)은 관리자가 `MembersView`에서 관리한다. 작성자 이름은 화면에 보낼 때만 `fill_author`가 넣어 AI와 대화 기록에는 남지 않는다. 대원 목록은 관리자의 보관 파일에만 넣고, 관리자의 파일에서만 되살린다.
- 기타점검은 하루 3건에 안 들어가므로 모든 화면과 파일에서 현장 부적합 뒤에 따로 둔다. 건수를 채우려고 분류를 바꾸지 않는다.
- 부적합 찾기(`FindView`)와 버튼 작성(`write_finding`)은 AI를 쓰지 않는다. 목록은 `safety_checks.py`의 `WORKS`에 있고, 키와 항목 순서는 옛 메시지의 메뉴 값이라 바꾸지 않는다(새 항목은 뒤에). 건수에 안 들어가는 항목(공도구, 비계, 정리정돈)과 금지 항목은 넣지 않는다. 나중에 금지된 항목은 지우지 않고 `banned=True`로 숨긴다. 보호구(`gear`)는 하루 1건만 된다. 결과는 AI 답변과 같은 형식으로 만들어 같은 검사와 저장을 거친다.
- 연습 모드(`PracticeView`)의 예시는 지어낸 것이다. 점검내용과 조치결과마다 `PRACTICE_MARK`를 붙이고, 가상의 현장·업체만 쓰며, 저장하거나 카톡 양식으로 만들지 않는다. 표시 없는 가짜 일지를 만드는 기능은 넣지 않는다(실제 점검 기록과 구분할 수 없다).
- 긴 글 스캔(`safety_scan.py`, `ScanView`): 20KB가 넘거나 양식이 3개 이상인 `.txt`. 사용자 요청으로 파일을 받으면 `ScanView.run`이 버튼 없이 끝까지 처리한다. 양식은 코드로, 나머지는 `SCAN_MODEL`(Haiku)이 읽는다. AI는 줄 번호와 제목만 돌려주고 내용은 원본에서 가져온다. 파일 내용은 메모리에만 둔다. 한 묶음(`PART_CHARS`)은 Haiku 단가가 5배가 되는 10만 토큰보다 작게 유지한다.
- 스캔은 현장을 가리지 않는다(사용자 요청). 파일과 함께 현장 이름을 적었을 때만 그 현장을 먼저 뽑고, 모자라면 다른 현장 것으로 채운다. `collect`는 전체 후보를 `JUDGE_PROMPT`로 걸러 15건을 한 건씩 만든다. 사용자 요청으로 오래된 것부터 뽑는다(`oldest_first`). 단, 일지에 저장할 수 없는 90일 지난 것과 날짜 없는 것은 맨 뒤다. 원래 날짜를 바꾸지 않는다. 90일이 지났거나 날짜가 없는 것은 오늘로 넣지 않고 취합본에만 둔다. 15건이 안 돼도 채우지 않는다. 다른 사람 것도 업무일지와 건수에 넣되, 작성자는 `finder`에 저장만 하고 일지 화면과 파일에는 표시하지 않는다.
- 취합한 것은 `safety_collected`에 내용 없이 해시(`found_key`: 위치, 협력사, 불합리사항)만 기억해 다음 파일에서 뺀다. 날짜, 번호, 작성자는 비교하지 않는다. 보관 파일에도 넣는다. 저장된 일지와 같은 문구(`same_finding`)도 다시 넣지 않는다. 취합 기억은 대원 모두가 같이 쓴다(`everyone_collected`). 동시에 보내도 겹치지 않게 만들기 전에 `claims`로 잡아 두고 끝나면 `release`로 푼다. 재시작 뒤에는 스캔 전에 `restore_everyone`이 모든 대원의 보관 파일을 읽는다. `found_key` 계산을 바꾸면 옛 기억이 무효가 된다.
- 그레이존 조회(`safety_zone.py`): 관리자가 구글 시트 링크를 DM으로 보내면 등록된다(settings `grayzone_sheet`, 관리자 보관 파일). 저장소가 공개이므로 시트 주소를 코드에 적지 않는다. `12/28 222`나 명단을 보내면 시트를 xlsx로 받아 `safety_sheet.py`(별도 프로세스)가 찾는다. AI를 쓰지 않고, 시트 내용과 명단은 저장하거나 로그에 남기지 않는다.
- 실제 시트는 구글 설문지 응답(4만 줄 이상, 최신이 맨 아래)이라 `search_form`이 줄 수 제한 없이 한 줄씩 읽고, 그날의 서로 다른 답을 하나도 버리지 않는다. 이름 칸은 보여 주지 않는다. 다른 모양이면 흔한 배치를 모두 찾는다. **사용자가 결과를 그대로 보고하므로 틀린 ✅가 나오면 안 된다.** 그날의 모든 답이 정확히 "정상 작업 진행"일 때만 ✅이고(`is_normal`), 답이 다르거나 애매하거나 설문지 모양이 아니면 직접 확인하라고 한다. 답이 다르면 시트의 탭과 줄 번호를 같이 보여 준다(`where`). 번호마다 시트의 그 줄로 가는 링크를 건다(`sheet_tabs`가 `htmlview` 페이지에서 탭 gid를 읽음). 링크는 덤이므로 실패하면 링크 없이 답하고, 탭이 확실하지 않으면 걸지 않으며, 봇이 켜질 때는 아무 일도 하지 않는다. 번호를 여러 개 물으면(50개까지, `72~80`과 줄바꿈 가능) 맨 위에 요약을 두고, 모든 번호가 요약에 한 번씩만 나온다. 날짜나 번호를 확실히 읽지 못하면 짐작하지 않고 오류로 답한다. 명단(양식)을 보내면 사용자 요청으로 정상(✅)인 모든 사람의 줄 바로 밑에 "오전 작업완료(정상작업진행)"를 쓰고, 버튼으로 오후로 바꾼다. 정상이 아닌 줄은 비워 두며, 앞날이면 완료라고 쓰지 않는다.
- 수기용 짧은 문구(`shorten`, `12/28 짧게`와 일지 화면의 버튼): 사용자가 손으로 쓰는 일지 칸이 작아서 만든 것. Haiku가 점검내용과 조치결과만 줄이고, `check_short`가 없던 숫자, 위치, 개선 확인이 생기면 버리고 원래 문구를 쓴다. 고정 끝맺음은 그대로다. 저장된 일지는 바꾸지 않는다.
- 일지 작성 금지 목록은 사용자의 회사가 정한 것이며 `FORBIDDEN_TOPICS`(코드 검사)와 `SYSTEM_PROMPT` 4장, `JUDGE_PROMPT`에 함께 있다. 바뀌면 세 곳을 같이 고친다. 금지 내용이 있는 건은 `drop_forbidden`이 "일지 작성 불가"로 바꿔 저장과 건수에서 뺀다(카톡 양식은 남긴다). 직접 수정도 저장하지 않는다. 2026-12에 팀장 지시로 대차 손잡이, 스프링쿨러, 정리정돈, GHS는 상태가 아니라 "작업 시 ~로 인한 ~ 위험"으로 돌려 쓴다(`SYSTEM_PROMPT` 13장, `blocked_in`). 본 사실은 바꾸지 않고, 작업자의 행동을 지어내지 않으며, 돌려 쓴 건은 알린다. 서류나 관리 내용(`PAPER_TOPICS`)은 돌려 쓰지 않는다. 스캔은 보호구를 날짜마다 1건까지만 뽑는다(`gear_days`).
