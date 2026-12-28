"""그레이존 번호 조회. AI를 쓰지 않고, 시트 내용과 명단은 저장하지도 로그에 남기지도 않는다."""
import asyncio
import json
import logging
import re
import sys
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path

import aiohttp
import discord

from safety import SafetyError, day_label, today_kst

log = logging.getLogger("safety")

SHEET_SETTING = "grayzone_sheet"
MAX_SHEET_BYTES = 15 * 1024 * 1024
MAX_NUMBERS = 30
NORMAL = "정상작업진행"
LINK_RE = re.compile(r"https://docs\.google\.com/spreadsheets/d/([\w-]{20,100})")
DAY_RE = re.compile(r"(?<!\d)(\d{1,2})\s*(?:/|월)\s*(\d{1,2})(?!\d)\s*일?")
WORDS_RE = re.compile(
    r"그레이존|오늘|어제|내일|정상|작업|진행|완료|상태|확인|여부|아닌지|인지|이야|야|맞아|맞나|알려|봐|줘|좀|번|은|는|이|의|[,·?.!~]"
)
ROSTER_RE = re.compile(r"^\s*(\S.*?)\s+(\d{2,4})\s*(?:번\s*)?\(?[^\n]*그레이존")
BAD_RE = re.compile(r"비\s*정상|정상\s*(?:작업\s*)?(?:아님|불가|안)|중지|보류|불가|취소|금지|미\s*진행|미\s*완료|미\s*작업|대기|없음")


@dataclass
class ZoneQuery:
    day: date
    numbers: list[int]
    lines: list[str] = field(default_factory=list)  # 명단을 보냈을 때만


def pick_day(text: str, today: date) -> tuple[date | None, str]:
    """Take the day out of the text. The year is the one that puts the day nearest to today."""
    if match := DAY_RE.search(text):
        days = []
        for year in (today.year - 1, today.year, today.year + 1):
            try:
                days.append(date(year, int(match[1]), int(match[2])))
            except ValueError:
                pass
        if days:
            return min(days, key=lambda day: abs((day - today).days)), text[:match.start()] + " " + text[match.end():]
    for word, shift in (("오늘", 0), ("어제", -1), ("내일", 1)):
        if word in text:
            return today + timedelta(days=shift), text
    return None, text


def roster_rows(lines: list[str]) -> list[tuple[int, str, int, bool]]:
    """(line, name, number, already has a status under it) for every roster line."""
    rows = [(at, match[1], int(match[2])) for at, line in enumerate(lines) if (match := ROSTER_RE.match(line))]
    starts = {at for at, _, _ in rows}
    result = []
    for at, name, number in rows:
        below = lines[at + 1].strip() if at + 1 < len(lines) else ""
        inline = lines[at].rpartition(")")[2].strip() if ")" in lines[at] else ""
        result.append((at, name, number, bool(inline) or bool(below) and at + 1 not in starts and not below.startswith("■")))
    return result


def zone_query(text: str, today: date) -> ZoneQuery | None:
    """Understand "12/28 222", "그레이존 222 199" or a pasted roster. Anything else is a normal memo."""
    text = text.strip().removeprefix("/")  # 명령어를 고르지 않고 글로 보낸 "/그레이존 12/28 72"
    lines = text.splitlines()
    if rows := roster_rows(lines):
        others = [line for at, line in enumerate(lines) if at not in {row[0] for row in rows}]
        day, _ = pick_day("\n".join(others), today)
        return ZoneQuery(day or today, list(dict.fromkeys(row[2] for row in rows))[:MAX_NUMBERS], lines)
    if len(text) > 100 or len(lines) > 3:
        return None
    day, rest = pick_day(text, today)
    named = "그레이존" in text
    if day is None and not named:
        return None
    # "오늘 10번 완료"의 두 자리 번호는 일지 번호일 수 있다.
    size = "{3,4}" if "완료" in text and not named else "{1,4}"
    rest = WORDS_RE.sub(" ", rest).split()
    if not rest or not all(re.fullmatch(rf"\d{size}", word) for word in rest):
        return None
    return ZoneQuery(day or today, list(dict.fromkeys(map(int, rest)))[:MAX_NUMBERS])


def is_normal(lines: list[str], form: bool = False) -> bool | None:
    """True or False only when the sheet says so in words. Colors and marks are not guessed."""
    if form:
        lines = [line.split(" · ")[0] for line in lines]  # 소속 이름은 판단에 쓰지 않는다.
    if any(BAD_RE.search(line) for line in lines):
        return False
    return True if lines and all("정상" in line for line in lines) else None


async def download(session: aiohttp.ClientSession, sheet: str) -> bytes:
    url = f"https://docs.google.com/spreadsheets/d/{sheet}/export?format=xlsx"
    data = bytearray()
    try:
        async with session.get(url, timeout=aiohttp.ClientTimeout(total=60)) as response:
            if response.status in (401, 403, 404, 410) or "accounts.google.com" in str(response.url.host):
                raise SafetyError(
                    f"구글이 시트를 열어 주지 않습니다. (응답 {response.status})\n"
                    "시트 공유가 **링크가 있는 모든 사용자 · 뷰어**인지 확인해 주세요."
                )
            if response.status != 200:
                raise SafetyError(f"구글 시트가 응답하지 않습니다. (응답 {response.status}) 잠시 뒤에 다시 보내 주세요.")
            async for part in response.content.iter_chunked(65536):
                data += part
                if len(data) > MAX_SHEET_BYTES:
                    raise SafetyError("시트가 너무 커서 읽지 못했습니다.")
    except (aiohttp.ClientError, asyncio.TimeoutError) as error:
        log.warning("시트 받기 실패: %s", type(error).__name__)
        raise SafetyError(f"호스팅에서 구글 시트에 연결하지 못했습니다. ({type(error).__name__})") from error
    if not data.startswith(b"PK"):
        raise SafetyError("시트 대신 로그인 화면이 왔습니다. 공유가 **링크가 있는 모든 사용자**인지 확인해 주세요.")
    return bytes(data)


async def read_sheet(data: bytes, day: date, numbers: list[int]) -> dict:
    process = await asyncio.create_subprocess_exec(
        sys.executable, str(Path(__file__).with_name("safety_sheet.py")), day.isoformat(), ",".join(map(str, numbers)),
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    try:
        output, errors = await asyncio.wait_for(process.communicate(data), timeout=150)
    except asyncio.TimeoutError as error:
        process.kill()
        await process.wait()
        raise SafetyError("시트를 읽는 데 너무 오래 걸렸습니다.") from error
    if process.returncode != 0:
        reason = (errors.decode("utf-8", "replace").strip().splitlines()[-1:] or [""])[0].split(":")[0]
        log.error("시트 읽기 실패: 종료 코드 %s, %s", process.returncode, reason)
        if "MemoryError" in reason or process.returncode < 0:
            raise SafetyError("시트가 너무 커서 읽지 못했습니다.")
        raise SafetyError(f"시트를 읽지 못했습니다. ({reason[:40]})")
    return json.loads(output)


def zone_text(query: ZoneQuery, result: dict) -> list[str]:
    """One short block for each number, always with what the sheet really says. Split to fit into messages."""
    def plain(value: str, limit: int) -> str:
        return discord.utils.escape_markdown(value[:limit] + ("…" if len(value) > limit else ""))

    blocks, missing = [], []
    form, last = result.get("form", False), result.get("last", {})
    room = max(60, 700 // max(1, len(query.numbers)))
    for number in query.numbers:
        lines = result["found"].get(str(number))
        if not lines:
            missing.append((number, lines is not None))
            continue
        state = {True: f"✅ **{NORMAL}**", False: "⛔ **정상 작업 아님**", None: "❔ **판단 못 함** · 시트 내용을 보세요"}
        filled = [line for line in lines if line]
        mark = state[is_normal(filled, form)]
        if len({is_normal([line], form) for line in filled}) > 1:
            mark = "⚠️ **답이 서로 다름 · 확인 필요**"
        blocks.append(f"**{number}번**　{mark}\n" + "\n".join(
            f"> {plain(line, max(40, room // len(filled)))}" for line in filled or ["(빈칸)"]
        ))
    if form:
        for number, seen in missing:
            if seen:
                when = f" (최근 {last[str(number)]})" if str(number) in last else ""
                blocks.append(f"🔎 **{number}번**　이 날짜에 올라온 답이 없습니다.{when}")
    elif known := [str(number) for number, seen in missing if seen]:
        blocks.append(f"🔎 **{', '.join(known)}번**　번호는 있는데 이 날짜 칸을 못 찾았습니다.")
    if unknown := [str(number) for number, seen in missing if not seen]:
        blocks.append(f"🔎 **{', '.join(unknown)}번**　시트에 없습니다.")
    if missing and not form:
        tabs = result["tabs"]
        names = ", ".join(plain(name, 20) for name in tabs[:8])
        blocks.append(f"-# 시트의 탭 {len(tabs)}개: {names}{' …' if len(tabs) > 8 else ''}")
    if result.get("cut"):
        blocks.append("-# ⚠ 시트가 커서 일부만 읽었습니다.")
    messages = [f"### 📋 그레이존 · {day_label(query.day.isoformat())}"]
    for block in blocks:
        if len(messages[-1]) + len(block) > 1900:
            messages.append(block)
        else:
            messages[-1] += "\n" + block
    return messages


def fill_roster(query: ZoneQuery, result: dict, name: str, status: str) -> tuple[str, int]:
    """Put the status under the roster lines that have none. With a known name, only under that person's lines."""
    rows = roster_rows(query.lines)
    mine = [row for row in rows if name and name in row[1]]
    lines, count = list(query.lines), 0
    for at, _, number, done in reversed(mine or rows):
        if not done and is_normal([line for line in result["found"].get(str(number), []) if line], result.get("form", False)):
            lines.insert(at + 1, status)
            count += 1
    return "\n".join(lines), count


class RosterView(discord.ui.View):
    """The sheet only tells whether work goes on. That a check is finished is for the person to say."""

    def __init__(self, user_id: int, make):
        super().__init__(timeout=3600)
        self.user_id, self.make, self.message = user_id, make, None

    async def change(self, interaction: discord.Interaction, status: str) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("본인만 누를 수 있습니다.", ephemeral=True)
            return
        await interaction.response.edit_message(content=self.make(status), view=self)

    @discord.ui.button(label="오전 완료로", emoji="☀️")
    async def morning(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.change(interaction, f"오전 작업완료 ({NORMAL})")

    @discord.ui.button(label="오후 완료로", emoji="🌙")
    async def afternoon(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.change(interaction, f"오후 작업완료 ({NORMAL})")

    @discord.ui.button(label="정상작업진행만", emoji="↩️")
    async def only(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.change(interaction, NORMAL)

    async def on_timeout(self) -> None:
        if self.message:
            try:
                await self.message.edit(view=None)
            except discord.HTTPException:
                pass


async def look_up(bot, query: ZoneQuery) -> dict:
    safety = bot.safety
    if not safety.zone_sheet():
        await bot.restore_members()  # 재시작 뒤에는 시트 주소가 관리자의 보관 파일에만 있다.
    sheet = safety.zone_sheet()
    if not sheet:
        raise SafetyError("등록된 그레이존 시트가 없습니다. 관리자가 구글 시트 링크를 봇에게 DM으로 보내면 등록됩니다.")
    return await read_sheet(await download(safety.session, sheet), query.day, query.numbers)


async def zone_command(bot, interaction: discord.Interaction, numbers: str, day: str) -> None:
    """`/그레이존`. The answer is shown only to the person who asked."""
    await interaction.response.defer(ephemeral=True, thinking=True)
    if not bot.can_use_safety(interaction.user.id):
        await bot.restore_members()
    if not bot.can_use_safety(interaction.user.id):
        await interaction.followup.send("사용 권한이 없습니다. 관리자에게 문의해 주세요.", ephemeral=True)
        return
    try:
        query = zone_query(f"그레이존 {day} {numbers}", today_kst().date())
        if not query:
            raise SafetyError("번호를 읽지 못했습니다. 번호는 `72` 또는 `72 222`, 날짜는 `12/28`처럼 적어 주세요.")
        texts = zone_text(query, await look_up(bot, query))
    except SafetyError as error:
        texts = [f"⚠️ {error}"]
    except Exception:
        log.exception("그레이존 조회 실패")
        texts = ["⚠️ 처리 중 오류가 났습니다. 다시 보내 주세요."]
    for text in texts:
        await interaction.followup.send(text, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


async def answer_zone(bot, message: discord.Message) -> bool:
    """Handle a sheet link or a grayzone question. False means it is a normal memo."""
    if message.attachments:
        return False
    link = LINK_RE.search(message.content)
    query = None if link else zone_query(message.content, today_kst().date())
    if not link and not query:
        return False
    user_id, safety = message.author.id, bot.safety
    if link:
        if not bot.is_admin_id(user_id):
            raise SafetyError("그레이존 시트는 관리자만 등록할 수 있습니다.")
        async with message.channel.typing():
            result = await read_sheet(await download(safety.session, link[1]), today_kst().date(), [])
        safety.set_zone_sheet(link[1])
        await message.channel.send(
            f"### ✅ 그레이존 시트를 등록했습니다\n탭 **{len(result['tabs'])}개**를 읽었습니다.\n"
            "이제 `12/28 222`처럼 **날짜와 번호**를 보내거나, 명단을 그대로 붙여 넣으세요.\n"
            "-# 대원들도 같이 쓸 수 있습니다."
        )
        return True
    async with message.channel.typing():
        result = await look_up(bot, query)
    for text in zone_text(query, result):
        await message.channel.send(text, allowed_mentions=discord.AllowedMentions.none())
    if not query.lines:
        return True
    name = safety.members().get(user_id, "").replace("JK", "").strip()

    def make(status: str) -> str:
        return "```\n" + fill_roster(query, result, name, status)[0].replace("`", "'") + "\n```"

    if fill_roster(query, result, name, NORMAL)[1]:
        if len(make(f"오전 작업완료 ({NORMAL})")) > 2000:
            raise SafetyError("명단이 길어서 채운 글을 보낼 수 없습니다. 둘로 나눠서 보내 주세요.")
        view = RosterView(user_id, make)
        view.message = await message.channel.send(make(NORMAL), view=view)
    return True
