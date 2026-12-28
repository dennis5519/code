# 📋 안전 업무일지 도우미 봇

건설 현장의 안전 점검 메모를 **업무일지 문구로 정리해 주는 Discord 봇**입니다.
봇에게 DM으로 메모를 보내면 AI가 정해진 양식으로 바꾸고, 날짜별로 모아 PDF까지 만들어 줍니다.

## ✨ 주요 기능

### 📝 일지 작성
- 짧은 메모나 메신저 양식, 양식 캡처를 일지 문구로 변환
- 정해진 끝맺음과 전문 용어로 정리하고, 바꾼 표현은 따로 안내
- AI 보완 의견은 일지 문구와 분리해서 표시
- `어제 ...`, `12/22 ...`처럼 보내면 지난 날짜 일지에 추가

### 🔍 점검 항목 찾기
- 작업 10가지마다 확인할 것 5개씩 안내
- 직접 본 항목을 버튼으로 골라 일지 작성 (AI 요금 없음)
- `오늘 작업: 덕트, 용접`처럼 보내면 그날 작업에 맞춰 표시

### 📂 긴 텍스트 파일 정리
- `.txt` 파일을 10만 줄까지 스캔해 일지로 쓸 만한 것을 최대 15건 정리
- 대원 중 누가 이미 정리한 것은 기억해 두고, 다음에는 새것만 정리
- 결과를 메시지, PDF, 텍스트 파일로 전달

### 📒 업무일지 관리
- 날짜별 보기, 검색, 수정, 복사, 삭제
- 같은 날 중복 내용 자동 제외
- 오늘과 이번 주 작성 현황 표시
- 휴대폰에서 읽기 쉬운 PDF와 엑셀 내보내기

### 📍 구글 시트 조회
- 날짜와 번호를 보내면 등록한 시트에서 그 칸을 찾아 작업 상태 표시
- 명단을 붙여 넣으면 빈 곳을 채워서 복사용으로 정리 (AI 사용 안 함)

### 🔔 알림과 연습
- 평일 아침 점검 주제, 오후 남은 건수, 금요일 PDF 백업 (끌 수 있음)
- 가상의 예시로 문구를 익히는 연습 모드 (`[연습용 예시]` 표시)

### 👥 관리자
- 사용할 대원 추가와 삭제
- AI 모델 선택과 이번 달 예상 비용 확인

## 💬 사용법

봇에게 DM으로 보냅니다.

| 보내는 말 | 기능 |
|---|---|
| 메모, 양식, 캡처 | 일지 문구로 변환 |
| `.txt` 파일 | 스캔해서 일지로 정리 |
| `찾기` | 작업별 점검 항목 |
| `오늘 작업: 덕트, 용접` | 오늘 작업에 맞는 항목 |
| `추천 고소작업대` | AI 점검 항목 추천 |
| `업무일지`, `12/22 일지` | 저장된 일지 보기 |
| `12/22 짧게` | 손으로 쓰기 좋게 줄인 문구 |
| `검색 단어` | 지난 일지 찾기 |
| `12/28 222` | 시트에서 그 번호의 상태 찾기 |
| `연습` | 연습용 예시 |

슬래시 명령어: `/안전일지`(사용법), `/업무일지`(일지 보기), `/그레이존`(번호로 작업 상태 찾기), `/도움말`(관리자용 안내)

## 🔒 개인정보

- 허용된 사용자만 쓸 수 있고, 일지는 각자 자기 것만 보입니다.
- 사진은 저장하지 않고, 일지 문구는 90일 뒤 삭제합니다.
- 전화번호는 일지 문구에서 자동으로 지웁니다.
- 보낸 글과 캡처는 AI 처리를 위해 Anthropic으로 전송됩니다. 사용하기 전에 소속 회사의 보안 규정을 확인하세요.
- AI가 정리한 문구이므로 제출하기 전에 내용을 직접 확인하세요.

## 🛠️ 설치

### Discord 봇 준비

1. [Discord Developer Portal](https://discord.com/developers/applications)에서 **New Application**을 만들고 **Bot** 메뉴에서 봇을 추가합니다.
2. 슬래시 명령어를 사용하므로 **Message Content Intent**는 켜지 않아도 됩니다. 이 봇은 서버 멤버 인텐트도 요구하지 않습니다.
3. OAuth2의 **URL Generator**에서 `bot` 범위를 선택하고 다음 권한을 지정합니다.
   - 채널 보기 (View Channels)
   - 메시지 보내기 (Send Messages)
   - 메시지 기록 보기 (Read Message History)
   - 임베드 링크 (Embed Links)
4. 생성된 URL로 봇을 서버에 초대합니다.

### 설치 및 실행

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

### 설정값

- `DISCORD_TOKEN`: Discord Bot 토큰 (필수)
- `ADMIN_IDS`: 추가 관리자 사용자 ID 목록 (쉼표 구분, 서버 관리자 권한도 인정)
- `DATABASE_PATH`: SQLite 파일 경로 (기본 `shufflebot.sqlite3`)
- `ANTHROPIC_API_KEY`: 안전감시단 도우미가 쓰는 Claude API 키 (없으면 이 기능만 꺼짐)
- `SAFETY_USER_IDS`: 도우미를 쓸 사용자 ID 목록 (쉼표 구분. `ADMIN_IDS`와 서버 소유자는 항상 가능)
- `SAFETY_DAILY_LIMIT`: 한 사람이 하루에 보낼 수 있는 횟수 (기본 60)
- `STREAM_STATUS_TEXT`, `STREAM_STATUS_URL`: Discord 상태 문구와 눌렀을 때 열 주소 (선택)

### 테스트

```powershell
python -m unittest -v test_parser.py test_safety.py
```

## 🧰 사용 기술

Python 3.12~3.13 · discord.py (Components V2) · Claude API · SQLite · fpdf2 · openpyxl

PDF 글꼴은 나눔고딕(`fonts/`, SIL Open Font License)입니다.
