# ShuffleBoost Discord 코드 알림 봇

Python 3.12~3.13, `discord.py` 2.6.1 이상 기반의 Windows용 봇입니다. 공개 Telegram 미리보기 `https://t.me/s/shuffleboost`를 기본 10초 간격으로 확인하고, 새 보너스 코드를 SQLite에 기록한 뒤 Discord Components V2 패널로 게시합니다.

## Discord 봇 준비

1. [Discord Developer Portal](https://discord.com/developers/applications)에서 **New Application**을 만들고 **Bot** 메뉴에서 봇을 추가합니다.
2. 슬래시 명령어를 사용하므로 **Message Content Intent**는 켜지 않아도 됩니다. 이 봇은 서버 멤버 인텐트도 요구하지 않습니다.
3. OAuth2의 **URL Generator**에서 `bot` 범위를 선택하고 다음 권한을 지정합니다.
   - 채널 보기 (View Channels)
   - 메시지 보내기 (Send Messages)
   - 메시지 기록 보기 (Read Message History; 불확실한 재전송 결과의 nonce 중복 확인에 필요)
   - 임베드 링크 (Embed Links)
   - 역할 관리 (Manage Roles; `/알림역할`에서 역할 생성과 역할 토글에 필요)
   - 역할 멘션 허용: 코드 알림 역할의 **Allow anyone to @mention this role** 설정을 켭니다. 봇 메시지는 설정된 알림 역할만 멘션하도록 제한됩니다.
4. 생성된 URL로 봇을 서버에 초대합니다. 봇의 역할은 알림 역할보다 위에 있어야 역할을 부여/제거할 수 있습니다.

## 설치 및 실행

Python 3.12 또는 3.13을 설치한 다음 PowerShell에서 이 폴더로 이동합니다.

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env
```

`.env`에서 `DISCORD_TOKEN`을 실제 봇 토큰으로 바꾸고, `ADMIN_IDS`에 관리자 Discord 사용자 ID를 쉼표로 구분해 입력합니다. 사용자 ID는 Discord 설정의 **고급 > 개발자 모드**를 켠 뒤 사용자 메뉴의 **사용자 ID 복사**로 확인할 수 있습니다. 토큰을 코드나 공개 저장소에 넣지 마세요.

GitHub에 소스를 올릴 때는 `.env` 대신 `.env.example`만 포함하세요. `.gitignore`가 실제 환경 설정, 가상환경, 로그와 SQLite 데이터베이스를 제외합니다. 봇 토큰이나 실제 관리자 ID를 `.env.example`에 넣지 마세요.

```powershell
python bot.py
```

시작 즉시 최신 글 페이지를 먼저 확인해 기준점을 설정하고, 과거 `BACKFILL_MAX_PAGES` 페이지는 백그라운드에서 기록합니다. 기존 게시물은 드랍하지 않습니다. 기본 10초마다 최신 페이지를 확인하며, 마지막 처리 번호보다 최신 글이 여러 페이지에 걸쳐 쌓였으면 `POLL_CATCHUP_MAX_PAGES` 한도 내에서 오래된 글부터 따라잡습니다. 본문에 코드가 없고 `shufflecommunity.com` 링크만 있는 새 글은, 사이트가 Cloudflare로 봇 접속을 막으므로 봇이 링크를 열지 않고 `ADMIN_IDS`의 관리자(비어 있으면 드랍 채널의 서버 소유자)에게 링크와 **코드 입력** 버튼이 있는 DM을 보냅니다. 입력한 코드는 일반 코드와 똑같이 패널, 역할 알림, DM으로 전송되며, 24시간 동안 입력이 없으면 대기를 끝냅니다. HTTP 429 응답은 `Retry-After`를 따릅니다. 슬래시 명령어는 봇 시작 시 Discord에 동기화되며 전파에 시간이 걸릴 수 있습니다. 관리자 계정으로 `/채널설정`을 실행하면 현재 채널이 드랍 채널로 지정됩니다.

## 설정값

- `DISCORD_TOKEN`: Discord Bot 토큰 (필수)
- `ADMIN_IDS`: 추가 관리자 사용자 ID 목록 (쉼표 구분, 서버 관리자 권한도 인정)
- `TG_CHANNEL`: 감시할 공개 Telegram 채널명 (`@` 없이, 기본 `shuffleboost`)
- `POLL_INTERVAL_SECONDS`: 조회 간격 초 (기본 10, 최소 10)
- `BACKFILL_MAX_PAGES`: 시작 시 백필 페이지 수 (기본 10)
- `POLL_CATCHUP_MAX_PAGES`: 중단 후 새 글 따라잡기 최대 페이지 수 (기본 20)
- `DATABASE_PATH`: SQLite 파일 경로 (기본 `shufflebot.sqlite3`)
- `ANTHROPIC_API_KEY`: 안전감시단 도우미가 쓰는 Claude API 키 (없으면 이 기능만 꺼짐)
- `SAFETY_USER_IDS`: 도우미를 쓸 사용자 ID 목록 (쉼표 구분. `ADMIN_IDS`와 서버 소유자는 항상 가능)
- `SAFETY_DAILY_LIMIT`: 한 사람이 하루에 보낼 수 있는 횟수 (기본 60)
- `PANEL_IMAGE_URL`: 패널 상단에 표시할 배너 이미지 주소 (선택, 비우면 표시 안 함)
- `STREAM_STATUS_TEXT`: Discord 스트리밍 상태 문구 (기본 `> yubin12 코드로 방송중 <`)
- `STREAM_STATUS_URL`: 스트리밍 상태를 눌렀을 때 열 주소 (기본 `https://www.twitch.tv/yubin12`)

## 명령어

- `/도움말`: 명령어 안내
- `/채널설정`: 현재 채널을 코드 드랍 채널로 지정
- `/알림역할 role:@역할` 또는 `/알림역할 create:true`: 알림 역할 지정/생성
- `/패널`: 고정 패널 하나를 최신 저장 코드로 갱신 (패널이 없을 때만 새로 생성)
- `/기록 count:10`: 지난 코드 기록 및 페이지 이동 버튼 (기본 10, 최대 50)
- `/기록동기화 pages:10`: 과거 게시물을 드랍 없이 기록에 백필
- `/상태`: 조회 시각, 마지막 글 번호, 코드 수, 실패/일시정지 상태 표시
- `/코드등록 post:글번호`: 링크로 올라온 글의 코드를 직접 입력해 전송 (번호를 비우면 대기 중인 최신 링크 글)
- `/안전일지`: 안전감시단 도우미 사용법
- `/업무일지`: 날짜별 업무일지 보기와 복사 (DM에 `업무일지`, `12/22 일지`라고 보내도 됨)
- `/일시정지` / `/재개`: 코드 드랍을 일시정지/재개
- `/테스트`: 패널 미리보기를 나에게만 표시 (기록에는 저장하지 않음)

관리자 전용 명령어는 서버 관리자 권한이 있거나 `ADMIN_IDS`에 등록된 사용자만 사용할 수 있습니다. 자동 드랍은 최초 한 번만 패널 메시지를 만들고, 이후에는 그 메시지를 수정해 코드 하나만 유지합니다. `/패널`도 같은 고정 메시지를 최신 저장 코드로 갱신합니다. 패널의 코드 복사/지난 코드/내 알림 설정 버튼은 명령어와 별개로 모든 사용자가 쓸 수 있습니다. 패널의 코드가 게시된 지 3시간이 지나면 회색 "지난 코드"로 바뀝니다.

새 코드가 나오면 다음과 같이 알립니다.

- **역할 알림**: 패널 수정은 알림을 울리지 않으므로, 역할을 멘션하는 짧은 메시지를 새로 보내고 이전 알림 메시지는 지웁니다. 게시된 지 3시간이 지난 코드는 멘션하지 않습니다.
- **공지 채널**: 드랍 채널이 공지 채널이면 알림 메시지를 자동으로 발행하고 지우지 않습니다.
- **DM 알림**: 복사/링크/DM 끄기 버튼이 있는 카드로 보냅니다. 최소 보너스 필터를 적용하되 금액을 알 수 없는 코드는 항상 보내며, 밤 무음을 켠 사용자에게는 23시~8시(한국 시간)에 소리 없이 보냅니다.

## 안전감시단 도우미

권한이 있는 사용자가 봇에게 DM으로 메모나 카톡 캡처를 보내면 부적합 카톡 양식과 안전점검일지 문구로 바꿔 줍니다. 번호와 건수는 한국 시간 기준 하루 동안 이어지고, 메모와 카톡 양식은 다음 날 삭제됩니다. 완성된 일지 문구는 날짜별로 90일 동안 보관하며, 같은 날 같은 내용은 자동으로 뺍니다. 사진은 저장하지 않습니다.

- 답변마다 오늘(3건)과 이번 주(15건) 현황을 보여 주고, 전문가 보완 의견은 일지 문구와 분리해서 보냅니다.
- 한 번이라도 사용한 사람에게 평일 07시(점검 주제)와 15시(남은 건수)에 DM을 보냅니다. `/안전일지`의 버튼으로 끌 수 있습니다.
- API 키는 [Claude Console](https://platform.claude.com)에서 만들어 `.env`의 `ANTHROPIC_API_KEY`에 넣습니다. 사용한 만큼 요금이 나오므로 Console에서 월 한도를 정해 두세요.
- 보낸 글과 사진은 Anthropic으로 전송됩니다. 회사 보안 규정을 먼저 확인하세요.
- 전화번호 삭제, 재해유형 목록, 금지어는 AI와 별도로 코드에서 한 번 더 검사합니다.

## 테스트

```powershell
python -m unittest -v test_parser.py test_safety.py
```

로그는 콘솔과 `bot.log`에 기록됩니다. 설정과 코드 기록은 `shufflebot.sqlite3`에 저장됩니다.