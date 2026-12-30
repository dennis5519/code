"""그레이존 번호 조회. AI를 쓰지 않고, 시트 내용과 명단은 저장하지도 로그에 남기지도 않는다."""
import asyncio
import html
import json
import logging
import re
import sys
import time
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path

import aiohttp
import discord

from safety import SafetyError, day_label, today_kst

log = logging.getLogger("safety")

SHEET_SETTING = "grayzone_sheet"
MAX_SHEET_BYTES = 15 * 1024 * 1024
MAX_NUMBERS, MAX_ROSTER = 50, 150
MAX_LINKS, SHOWN_LINKS = 30, 5  # 답이 다른 번호의 줄마다 거는 링크: 전체와 번호 하나에
LINK_SECONDS = 8  # 링크를 준비하는 데 쓰는 시간. 넘으면 링크 없이 답한다.
TAB_CACHE_SECONDS = 3600
TEAM = "제이케이|JK"  # 누락 확인에서 우리 업체로 보는 소속
NOON = 12  # 이 시각 전에 입력했으면 오전, 뒤면 오후
MAX_SHOWN = 8  # 번호 하나에 보여 줄 답의 수. 판단은 모든 답으로 한다.
NORMAL = "정상작업진행"
MORNING, AFTERNOON = f"오전 작업완료({NORMAL})", f"오후 작업완료({NORMAL})"  # 사용자가 정한 양식
LINK_RE = re.compile(r"https://docs\.google\.com/spreadsheets/d/([\w-]{20,100})")
DAY_RE = re.compile(r"(?<![\d./-])(\d{1,2})\s*(?:[/.-]|월)\s*(\d{1,2})(?![\d/-])\s*일?")
FULL_DAY_RE = re.compile(r"(?<!\d)(20\d{2})\s*[./년-]\s*(\d{1,2})\s*[./월-]\s*(\d{1,2})(?!\d)\s*일?")  # "2026.12.30"
WORDS_RE = re.compile(
    r"그레이존|오늘|어제|내일|정상|작업|진행|완료|상태|확인|여부|아닌지|인지|이야|야|맞아|맞나|알려|봐|줘|좀|번|은|는|이|의|[,·?.!~]"
)
RANGE_RE = re.compile(r"(?<!\d)(\d{1,4})\s*번?\s*[~∼～]\s*(\d{1,4})(?!\d)")  # "72~80"
ITEM_RE = re.compile(r"\s*(\d{1,2})[.)]\s+(?=\d)")  # "1. 72"의 앞 순번
# "홍길동 194(그레이존,천장속)". 한 줄에 번호가 여러 개일 수 있다.
ROSTER_RE = re.compile(r"\s*([^\d]*[^\d\s])\s*(\d[\d\s,·번]*)\(?[^\d]*")

# "홍길동 38"처럼 이름과 번호만 있는 명단. 제목에 그레이존이 있을 때만 명단으로 본다.
PLAIN_RE = re.compile(r"\s*([가-힣]{2,5}(?:\s?(?:대원|조장|반장|님))?)\s+(\d{1,4}(?:[\s,·번]+\d{1,4})*)\s*번?\s*(?:\([^()]*\))?\s*")


@dataclass
class ZoneQuery:
    day: date
    numbers: list[int]
    lines: list[str] = field(default_factory=list)  # 명단을 보냈을 때만
    unread: list[str] = field(default_factory=list)  # 번호를 읽지 못한 명단 줄


def pick_day(text: str, today: date) -> tuple[date | None, str]:
    """Take the day out of the text. The year is the one that puts the day nearest to today."""
    if match := FULL_DAY_RE.search(text):
        try:
            return date(*map(int, match.groups())), text[:match.start()] + " " + text[match.end():]
        except ValueError:
            return None, text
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


def drop_day(text: str) -> str:
    return DAY_RE.sub(" ", FULL_DAY_RE.sub(" ", text))


def roster_rows(lines: list[str]) -> list[tuple[int, str, list[int], bool]]:
    """(line, name, numbers, already has a status) for every roster line."""
    rows = []
    for at, line in enumerate(lines):
        head, zone, _ = line[:200].partition("그레이존")
        if zone and (match := ROSTER_RE.fullmatch(head)):
            numbers = re.findall(r"\d+", match[2])
            if max(map(len, numbers)) <= 4:
                rows.append((at, match[1], list(map(int, numbers))))
    if not rows and re.search(r"그레이존|누락", "\n".join(lines)):
        plain = [(at, PLAIN_RE.fullmatch(line[:200])) for at, line in enumerate(lines)]
        rows = [(at, match[1], list(map(int, re.findall(r"\d+", match[2])))) for at, match in plain if match]
        rows = rows if len(rows) > 1 else []  # 한 줄뿐이면 메모일 수 있다.
    starts = {at for at, _, _ in rows}
    result = []
    for at, name, numbers in rows:
        below = lines[at + 1].strip() if at + 1 < len(lines) else ""
        inline = lines[at].rpartition(")")[2].strip() if ")" in lines[at] else ""
        waiting = not below or at + 1 in starts or "그레이존" in below or re.match(r"■|[A-Z]\d", below)
        result.append((at, name, numbers, bool(inline) or not waiting))
    return result


def check_size(numbers, limit: int = MAX_NUMBERS) -> list[int]:
    numbers = list(dict.fromkeys(numbers))
    if len(numbers) > limit:
        raise SafetyError(f"번호는 한 번에 {limit}개까지 찾습니다. 나눠서 보내 주세요.")
    return numbers


def drop_item_marks(lines: list[str]) -> list[str]:
    """Remove "1. ", "2. " in front of listed numbers, so they aren't looked up as numbers themselves."""
    marks = [(at, match) for at, line in enumerate(lines) if (match := ITEM_RE.match(line))]
    if len(marks) < 2 or [int(match[1]) for _, match in marks] != list(range(1, len(marks) + 1)):
        return lines
    ends = {at: match.end() for at, match in marks}
    return [line[ends.get(at, 0):] for at, line in enumerate(lines)]


def spread(words: list[str]) -> list[int]:
    """Numbers of the words, where "72_80" is every number from 72 to 80."""
    numbers: list[int] = []
    for word in words:
        first, _, last = word.partition("_")
        low, high = int(first), int(last or first)
        if low > high:
            raise SafetyError(f"`{low}~{high}`은 순서가 거꾸로입니다. `{high}~{low}`처럼 적어 주세요.")
        numbers += range(low, high + 1)
    return numbers


def zone_query(text: str, today: date) -> ZoneQuery | None:
    """Understand "12/28 222", "그레이존 222 199", "12/28 72~80", one number per line or a pasted roster. Anything else is a normal memo."""
    text = text.strip().removeprefix("/")  # 명령어를 고르지 않고 글로 보낸 "/그레이존 12/28 72"
    lines = text.splitlines()
    if rows := roster_rows(lines):
        others = [line for at, line in enumerate(lines) if at not in {row[0] for row in rows}]
        day, _ = pick_day("\n".join(others), today)
        unread = [
            line.strip() for line in others
            if ("그레이존" in line or re.match(r"\s*[가-힣]{2,5}\s*\d", line)) and re.search(r"\d", drop_day(line))
        ]
        return ZoneQuery(day or today, check_size((number for row in rows for number in row[2]), MAX_ROSTER), lines, unread)
    if len(text) > 600:
        return None
    day, rest = pick_day("\n".join(drop_item_marks(lines)), today)
    named = "그레이존" in text
    if day is None and not named:
        return None
    # "오늘 10번 완료"의 두 자리 번호는 일지 번호일 수 있다.
    size = "{3,4}" if "완료" in text and not named else "{1,4}"
    rest = WORDS_RE.sub(" ", RANGE_RE.sub(r" \1_\2 ", rest)).split()
    if day is None and len(rest) > 1 and (match := re.fullmatch(r"(\d{2})(\d{2})", rest[0])):
        # "1228 72"의 앞은 날짜다. 번호로 보면 다른 날의 답을 주게 된다.
        day, _ = pick_day(f"{match[1]}/{match[2]}", today)
        rest = rest[1:] if day else []
    if not rest or not all(re.fullmatch(rf"\d{size}(?:_\d{size})?", word) for word in rest):
        return None
    return ZoneQuery(day or today, check_size(spread(rest)))


def is_normal(result: dict, number: int) -> bool | None:
    """True only when every answer for the day is exactly "정상 작업 진행", because the result is reported.

    None means it can't be told: no answer, different answers, other words, or a sheet that isn't the form.
    """
    if not result.get("form"):
        return None
    states = {re.sub(r"\s", "", line.split(" · ")[0]) for line in result["found"].get(str(number), [])}
    if states == {NORMAL}:
        return True
    return False if len(states) == 1 and "취소" in min(states) else None


async def download(session: aiohttp.ClientSession, sheet: str) -> bytes:
    url = f"https://docs.google.com/spreadsheets/d/{sheet}/export?format=xlsx"
    data, started = bytearray(), time.monotonic()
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
    log.info("그레이존 시트 받기 %.1f초", time.monotonic() - started)
    return bytes(data)


def tab_ids(page: str) -> dict[str, str]:
    """Tab names and their gid from the sheet's public web page. Empty when the page looks different."""
    def plain(name: str) -> str:
        return html.unescape(re.sub(
            r"\\(?:x([0-9a-fA-F]{2})|u([0-9a-fA-F]{4})|(.))",
            lambda match: chr(int(match[1] or match[2], 16)) if match[1] or match[2] else match[3], name,
        ))

    found = re.findall(r'name:\s*"((?:[^"\\]|\\.){1,100})"[^{}]{0,400}?\bgid:\s*"(\d+)"', page)
    found += [(name, gid) for gid, name in re.findall(r'id="sheet-button-(\d+)"[^>]*>\s*<a[^>]*>([^<]{1,200})</a>', page)]
    return {plain(name): gid for name, gid in found}


tab_cache: dict[str, tuple[float, dict[str, str]]] = {}  # 시트마다 읽은 시각과 탭 번호. 답은 여기에 두지 않는다.


async def sheet_tabs(session: aiohttp.ClientSession, sheet: str) -> dict[str, str]:
    """Tab names and gids for the links. Links are an extra, so any trouble here only means no links."""
    read_at, known = tab_cache.get(sheet, (0.0, {}))
    if known and time.monotonic() - read_at < TAB_CACHE_SECONDS:
        return known
    page, status = bytearray(), 0
    try:
        async with asyncio.timeout(LINK_SECONDS):
            async with session.get(f"https://docs.google.com/spreadsheets/d/{sheet}/htmlview") as response:
                status = response.status
                if status == 200:
                    async for part in response.content.iter_chunked(65536):
                        page += part
                        if len(page) > 2 * 1024 * 1024:
                            break
        found = tab_ids(page.decode("utf-8", "replace"))
    except Exception as error:  # 링크 때문에 조회가 실패하면 안 된다.
        log.warning("시트 링크 준비 실패, 링크 없이 답합니다: %s", type(error).__name__)
        return {}
    if found:
        tab_cache[sheet] = (time.monotonic(), found)
    else:
        log.warning("시트의 탭 번호를 찾지 못했습니다. (응답 %s, %s바이트)", status, len(page))
    return found


def row_links(sheet: str, tabs: list[str], ids: dict[str, str]) -> dict[str, str]:
    """For each tab, the start of a link to one of its rows. A tab that isn't sure gets none."""
    base = f"https://docs.google.com/spreadsheets/d/{sheet}/edit#"
    links = {tab: f"{base}gid={ids[tab]}&range=A" for tab in tabs if tab in ids}
    if not ids and len(tabs) == 1:
        links = {tabs[0]: f"{base}range=A"}  # 탭이 하나면 번호가 없어도 그 탭이 열린다.
    return links


async def read_sheet(session: aiohttp.ClientSession, sheet: str, day: date, numbers: list[int], team: str = "") -> dict:
    """Download the sheet and read it in another process, which gets ready during the download."""
    process = await asyncio.create_subprocess_exec(
        sys.executable, str(Path(__file__).with_name("safety_sheet.py")), day.isoformat(),
        *(("team", team) if team else (",".join(map(str, numbers)),)),
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    try:
        data = await download(session, sheet)
        started = time.monotonic()
        output, errors = await asyncio.wait_for(process.communicate(data), timeout=150)
    except asyncio.TimeoutError as error:
        raise SafetyError("시트를 읽는 데 너무 오래 걸렸습니다.") from error
    finally:
        if process.returncode is None:  # 받지 못했거나 너무 오래 걸렸으면 남겨 두지 않는다.
            process.kill()
            await process.wait()
    if process.returncode != 0:
        reason = (errors.decode("utf-8", "replace").strip().splitlines()[-1:] or [""])[0].split(":")[0]
        log.error("시트 읽기 실패: 종료 코드 %s, %s", process.returncode, reason)
        if "MemoryError" in reason or process.returncode < 0:
            raise SafetyError("시트가 너무 커서 읽지 못했습니다.")
        raise SafetyError(f"시트를 읽지 못했습니다. ({reason[:40]})")
    result = json.loads(output)
    log.info(
        "그레이존 시트 읽기 %.1f초 (%s, %dKB)", time.monotonic() - started, "빠른 방식" if result.get("fast") else "원래 방식", len(data) // 1024
    )
    return result


def zone_text(query: ZoneQuery, result: dict) -> list[str]:
    """One short block for each number, always with what the sheet really says. Split to fit into messages."""
    def plain(value: str, limit: int) -> str:
        return discord.utils.escape_markdown(value[:limit] + ("…" if len(value) > limit else ""))

    blocks, missing = [], []
    normal, stopped, unsure = [], [], []  # 여러 개를 물었을 때 맨 위에 보여 줄 요약
    links, linked = result.get("links", {}), 0
    form, last = result.get("form", False), result.get("last", {})
    room = max(60, 700 // max(1, len(query.numbers)))
    for number in query.numbers:
        lines = result["found"].get(str(number))
        if not lines:
            missing.append((number, lines is not None))
            continue
        places = result.get("where", {}).get(str(number), [])
        places = places if len(places) == len(lines) else []
        # 정상인 번호는 마지막 답의 줄로 가는 링크 하나, 답이 다른 번호는 줄마다 하나
        jump = f"　[↗ 시트](<{links[places[-1][0]]}{places[-1][1]}>)" if places and places[-1][0] in links else ""
        spots = [""] * len(lines)
        states = {line.split(" · ")[0].replace(" ", "") for line in lines}
        group = {True: normal, False: stopped, None: unsure}[is_normal(result, number)]
        mark = {True: f"✅ **{NORMAL}**", False: "⛔ **정상 작업 아님**", None: "❔ **판단 못 함 · 직접 확인**"}[
            is_normal(result, number)
        ]
        if form and len(states) > 1:
            mark = "⚠️ **답이 서로 다름 · 직접 확인**"
            # 사용자가 시트에서 바로 찾아볼 수 있게 탭과 줄 번호를 붙인다.
            if places:
                many = len({tab for tab, _ in places}) > 1 or len(result.get("tabs", [])) > 1
                spots = [f"{plain(tab, 20) + ' 탭 ' if many else ''}{at}번째 줄" for tab, at in places]
            # 화면에 다 못 넣을 때 취소 같은 다른 답이 가려지지 않게 앞에 둔다.
            order = sorted(range(len(lines)), key=lambda index: lines[index].replace(" ", "").startswith(NORMAL))
            lines, spots = [lines[index] for index in order], [spots[index] for index in order]
            for index in range(min(SHOWN_LINKS, len(lines)) if places else 0):
                tab, at = places[order[index]]
                if tab in links and linked < MAX_LINKS:
                    label = spots[index].replace("[", "(").replace("]", ")")
                    spots[index] = f"[{label}](<{links[tab]}{at}>)"
                    linked += 1
                    jump = ""
        limit = min(500, max(60, room // len(lines)))
        shown = [
            f"> {plain(line or '(빈칸)', limit)}" + (f" · {spot}" if spot else "")
            for line, spot in zip(lines[:MAX_SHOWN], spots)
        ]
        if len(lines) > MAX_SHOWN:
            shown.append(f"> … 외 {len(lines) - MAX_SHOWN}개")
        group.append((number, f"**{number}번**　{mark}{jump}\n" + "\n".join(shown)))
    # 확인이 필요한 것을 먼저, 정상인 것은 뒤에 둔다.
    blocks += [block for group in (stopped, unsure) for _, block in group]
    if form:
        for number, seen in missing:
            if seen:
                when = f" (최근 {last[str(number)]})" if str(number) in last else ""
                blocks.append(f"🔎 **{number}번**　이 날짜에 올라온 답이 없습니다.{when}")
    elif known := [str(number) for number, seen in missing if seen]:
        blocks.append(f"🔎 **{', '.join(known)}번**　번호는 있는데 이 날짜 칸을 못 찾았습니다.")
    if unknown := [str(number) for number, seen in missing if not seen]:
        blocks.append(f"🔎 **{', '.join(unknown)}번**　시트에 없습니다.")
    blocks += [block for _, block in normal]
    if missing and not form:
        tabs = result["tabs"]
        names = ", ".join(plain(name, 20) for name in tabs[:8])
        blocks.append(f"-# 시트의 탭 {len(tabs)}개: {names}{' …' if len(tabs) > 8 else ''}")
    if not form:
        blocks.append("-# ⚠ 설문지 응답 시트가 아니라서 정상인지 판단하지 않았습니다.")
    if query.unread:
        blocks.append("⚠️ 번호를 읽지 못한 줄\n" + "\n".join(f"> {plain(line, 60)}" for line in query.unread[:MAX_SHOWN]))
    if result.get("cut"):
        blocks.append("-# ⚠ 시트가 커서 일부만 읽었습니다.")
    messages = [f"### 📋 그레이존 · {day_label(query.day.isoformat())}\n-# {today_kst():%H:%M}에 읽은 시트 기준"]
    if len(query.numbers) > 1:
        lines = [
            f"{label} **{len(group)}개** · {', '.join(str(number) for number, _ in group)}"
            for label, group in (
                (f"✅ {NORMAL}", normal), ("⛔ 정상 작업 아님", stopped), ("⚠️ 직접 확인", unsure), ("🔎 답 없음", missing)
            ) if group
        ]
        messages[0] += f"\n**모두 {len(query.numbers)}개**\n" + "\n".join(lines) + "\n"
    for block in blocks:
        if len(messages[-1]) + len(block) > 1900:
            messages.append(block)
        else:
            messages[-1] += "\n" + block
    return messages


def missing_query(text: str, today: date) -> ZoneQuery | None:
    """Understand "누락", "누락 12/29", "누락 92 93" or "누락" on top of a pasted roster, and the daily "name number" roster as it is. A memo that only starts with 누락 isn't one."""
    text = text.strip().removeprefix("/")
    first, _, below = text.partition("\n")
    match = re.match(r"(?:그레이존\s*)?(?:입력\s*)?누락(?=$|[\s\d?!.])", first.strip())
    lines = text.splitlines()
    if not match and (rows := roster_rows(lines)) and not any("그레이존" in lines[at] for at, *_ in rows):
        # 단톡방에 매일 올라오는 "이름 번호" 명단은 그대로 보내도 누락을 확인한다. 앞날 것은 정상작업만 본다.
        query = zone_query(text, today)
        return query if query and query.day <= today else None
    if not match:
        return None
    if roster_rows(lines):
        return zone_query(text, today)
    rest = f"{first[match.end():]}\n{below}"
    rest = re.sub(r"해\s*(?:줘|주세요)|주세요|누구|사람|대원", " ", rest)
    if not WORDS_RE.sub(" ", drop_day(rest)).strip():
        return ZoneQuery(pick_day(rest, today)[0] or today, [])
    return zone_query(f"그레이존 {rest}", today)


def missing_text(query: ZoneQuery, result: dict, now) -> tuple[list[str], str, str]:
    """(messages, text to paste into the chat, whether everything is in). Names people, so only what the sheet shows is called missing."""
    def plain(value: str) -> str:
        return discord.utils.escape_markdown(value or "이름 없음")

    def short(numbers: list[int]) -> str:
        return ", ".join(map(str, numbers[:30])) + (f" 외 {len(numbers) - 30}개" if len(numbers) > 30 else "")

    def same(one: str, other: str) -> bool:
        one, other = (re.sub(r"\s|\d|JK|대원|조장|반장|님", "", name, flags=re.IGNORECASE) for name in (one, other))
        return bool(one and other) and (one in other or other in one)

    day = query.day.isoformat()
    halves: dict[int, dict[str, list]] = {}
    for number, name, sent, status in result["entries"]:
        spots = halves.setdefault(number, {"오전": [], "오후": [], "기타": []})
        off = "취소" in status and re.search(r"전일|종일", status)
        half = "기타" if off or not sent.startswith(day) else "오전" if int(sent[11:13]) < NOON else "오후"
        spots[half].append((sent, name, "전일 취소" if off else ""))
    owners: dict[int, list[str]] = {}
    for _, name, numbers, _ in roster_rows(query.lines):
        for number in numbers:
            owners.setdefault(number, []).append(name.strip(" ■-·"))
    # 오전에 물으면 오후 것은 아직 안 한 것이 당연하다.
    early = query.day == now.date() and now.hour < NOON
    due = ["오전"] if early else ["오전", "오후"]
    recent = {int(number): seen for number, seen in result["recent"].items()}
    others = set(result["others"])
    asked = query.numbers or sorted(set(halves) | (others & set(recent)))

    partly, nothing, unsure, done, paste = [], [], [], {}, []
    absent: dict[str, list[int]] = {}  # 명단의 담당자마다 입력이 없는 번호
    missed = 0
    for number in asked:
        spots = halves.get(number)
        who = ", ".join(owners.get(number, []))
        if not spots:
            missed += 1
            if who:
                absent.setdefault(who, []).append(number)
                continue
            seen = recent.get(number)
            nothing.append(f"> **{number}번**" + (f" · 최근 입력 {plain(seen[1])} {seen[0]}" if seen else ""))
            paste.append(f"{number}번 {'·'.join(due)}")
            continue
        names = list(dict.fromkeys(name for half in spots.values() for _, name, _ in half))
        if owners.get(number) and not any(same(owner, name) for owner in owners[number] for name in names):
            label = f"{plain(who)} 담당 · {plain(', '.join(names))} 입력"
        else:
            label = plain(", ".join(names))
        gone = [half for half in due if not spots[half]]
        if gone and any(off for *_, off in spots["기타"]):  # 종일 취소는 한 번만 등록해도 오전과 오후가 다 된 것이다.
            done.setdefault(f"{label} · 전일 취소로 등록", []).append(number)
        elif spots["기타"] and gone:
            unsure.append(f"> **{number}번** {label} · 다른 날이나 모르는 시각에 입력")
        elif gone:
            shown = [
                f"{half} ❌" if half in gone else f"{half} ✅ {spots[half][-1][0][11:]}" if spots[half] else f"{half} 아직"
                for half in ("오전", "오후")
            ]
            partly.append(f"> **{number}번** {label} · {' · '.join(shown)}")
            paste.append(f"{number}번 {'·'.join(gone)}" + (f" ({who or ', '.join(filter(None, names))})" if who or any(names) else ""))
        else:
            done.setdefault(label, []).append(number)

    nothing = [f"> {plain(who)} · **{', '.join(map(str, numbers))}번**" for who, numbers in absent.items()] + nothing
    paste = [f"{who} {', '.join(map(str, numbers))}번 {'·'.join(due)}" for who, numbers in absent.items()] + paste
    count = sum(map(len, done.values()))
    head = (
        f"### 📋 그레이존 누락 확인 · {day_label(day)}\n-# JK 입력만 · {now:%H:%M}에 읽은 시트 기준 · 낮 12시로 오전/오후 구분\n"
        f"❌ 한쪽 빠짐 **{len(partly)}개** · ❌ 입력 없음 **{missed}개** · ✅ 완료 **{count}개**"
        + (f" · ⚠️ 확인 **{len(unsure)}개**" if unsure else "") + ("\n-# 아직 오전이라 오전 입력만 봤습니다." if early else "")
    )
    why = "" if query.numbers else "\n-# 최근 2주 안에 JK가 입력했고, 오늘은 다른 업체만 입력한 번호".replace("오늘", "이날")
    lines = [head]
    for title, rows in (
        ("❌ 한쪽 빠짐", partly), ("❌ 입력 없음" + why.replace("\n", "**\n", 1), nothing), ("⚠️ 직접 확인", unsure),
        ("✅ 완료" + ("(오전)" if early else "(오전·오후)"), [
            f"> {label} · {', '.join(map(str, numbers))}" for label, numbers in sorted(done.items())
        ]),
    ):
        if rows:
            lines += [f"\n**{title}" + ("" if "**" in title else "**"), *rows]
    if result["unread"]:
        lines += ["\n**⚠️ 번호를 읽지 못한 입력**", *(f"> {plain(name)} · {plain(value or '(빈칸)')}" for name, value in result["unread"])]
    if query.numbers:
        extra = [
            f"> {plain(', '.join(dict.fromkeys(name for half in halves[number].values() for _, name, _ in half)))} · {number}번"
            for number in sorted(set(halves) - set(query.numbers))
        ] if nothing and query.lines else []
        if extra:
            lines += ["\n**🔎 명단에 없는 번호로 들어온 입력**\n-# 번호를 잘못 고른 것일 수 있습니다.", *extra]
        if query.unread:
            lines += ["\n**⚠️ 번호를 읽지 못한 명단 줄**", *(f"> {plain(line[:60])}" for line in query.unread)]
    else:
        if away := sorted(others - set(halves) - set(recent)):
            lines.append(f"\n-# 🔎 다른 업체만 입력(JK 담당이 아닐 수 있음): {short(away)}")
        if quiet := sorted(set(recent) - set(halves) - others):
            lines.append(f"-# 🔎 최근 2주 안에 JK가 입력했지만 이날은 아무도 없음: {short(quiet)}")
        lines.append("-# 담당 명단 없이 찾은 것이라 빠진 번호가 더 있을 수 있습니다. 정확히 보려면 `누락 92 93 197~210`처럼 번호를 같이 보내 주세요.")
    if not result["named"]:
        lines.append("-# ⚠ 시트에서 이름 칸을 찾지 못했습니다.")
    messages = [""]
    for line in lines:
        while line:
            piece, line = line[:1900], line[1900:]
            if len(messages[-1]) + len(piece) > 1900:
                messages.append("")
            messages[-1] += ("\n" if messages[-1] else "") + piece.removeprefix("" if messages[-1] else "\n")
    text = f"{query.day.month}/{query.day.day} 그레이존 입력 누락\n" + "\n".join(paste) if paste else ""
    left = len(asked) - count
    halves_due = "·".join(due)
    if left:
        verdict = (
            f"## {'❌ 아직 전체 등록 안 됨' if missed or partly else '⚠️ 직접 확인 필요'}\n"
            f"{len(asked)}개 중 **{count}개 완료** · **{left}개 남음**"
        )
    elif not query.numbers:  # 담당 명단이 없으면 전체가 몇 개인지 모른다.
        verdict = "## 🔎 찾은 누락 없음\n전체 등록 완료인지는 담당 명단을 보내야 알 수 있습니다."
    elif query.unread:
        verdict = f"## ⚠️ 직접 확인 필요\n읽은 {count}개는 모두 완료 · 번호를 읽지 못한 줄이 있습니다."
    else:
        what = "담당 그레이존 전체" if query.lines else "물어본 번호 모두"
        verdict = f"## ✅ {what} {'오전 ' if early else ''}등록 완료\n**{count}개** 모두 {halves_due} 등록됨"
        verdict += "\n-# 오후 등록은 낮 12시 뒤에 다시 확인해 주세요." if early else ""
    return messages, text, verdict


async def missing_answer(bot, query: ZoneQuery) -> list[str]:
    now = today_kst()
    if query.day > now.date():
        raise SafetyError("아직 오지 않은 날은 누락을 확인할 수 없습니다.")
    sheet = await find_sheet(bot)
    result = await read_sheet(bot.safety.session, sheet, query.day, [], TEAM)
    if not result["form"]:
        raise SafetyError("설문지 응답 시트에서 번호와 소속 칸을 찾지 못해 누락을 확인할 수 없습니다.")
    messages, paste, verdict = missing_text(query, result, now)
    if paste and len(paste) < 1900:
        messages.append("```\n" + paste.replace("`", "'") + "\n```")
    return [*messages, verdict]  # 전체 완료인지는 늘 맨 밑에 따로 보여 준다.


def fill_roster(query: ZoneQuery, result: dict, status: str) -> tuple[str, int]:
    """Put the status under every roster line that has none and whose numbers are all normal."""
    lines, count = list(query.lines), 0
    for at, _, numbers, done in reversed(roster_rows(query.lines)):
        if not done and all(is_normal(result, number) for number in numbers):
            lines.insert(at + 1, status)
            count += 1
    return "\n".join(lines), count


class RosterView(discord.ui.View):
    """The sheet only tells whether work goes on, so the person can change what is written about finishing."""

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
        await self.change(interaction, MORNING)

    @discord.ui.button(label="오후 완료로", emoji="🌙")
    async def afternoon(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.change(interaction, AFTERNOON)

    @discord.ui.button(label="정상작업진행만", emoji="↩️")
    async def only(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.change(interaction, NORMAL)

    async def on_timeout(self) -> None:
        if self.message:
            try:
                await self.message.edit(view=None)
            except discord.HTTPException:
                pass


async def find_sheet(bot) -> str:
    safety = bot.safety
    if not safety.zone_sheet():
        await bot.restore_members()  # 재시작 뒤에는 시트 주소가 관리자의 보관 파일에만 있다.
    sheet = safety.zone_sheet()
    if not sheet:
        raise SafetyError("등록된 그레이존 시트가 없습니다. 관리자가 구글 시트 링크를 봇에게 DM으로 보내면 등록됩니다.")
    return sheet


async def look_up(bot, query: ZoneQuery) -> dict:
    safety, sheet = bot.safety, await find_sheet(bot)
    preparing = asyncio.create_task(sheet_tabs(safety.session, sheet))  # 시트를 받는 동안 같이 준비한다.
    try:
        result = await read_sheet(safety.session, sheet, query.day, query.numbers)
        if result["form"]:
            result["links"] = row_links(sheet, result["tabs"], await preparing)
        return result
    finally:
        preparing.cancel()


async def zone_command(bot, interaction: discord.Interaction, numbers: str, day: str) -> None:
    """`/그레이존`. The answer is shown only to the person who asked."""
    await interaction.response.defer(ephemeral=True, thinking=True)
    if not bot.can_use_safety(interaction.user.id):
        await bot.restore_members()
    if not bot.can_use_safety(interaction.user.id):
        await interaction.followup.send("사용 권한이 없습니다. 관리자에게 문의해 주세요.", ephemeral=True)
        return
    try:
        today = today_kst().date()
        known = not day or pick_day(day if DAY_RE.search(day) else re.sub(r"^\s*(\d{2})(\d{2})\s*$", r"\1/\2", day), today)[0]
        missing = missing_query(f"{numbers} {day}", today) if known else None
        query = missing or (zone_query(f"그레이존 {day} {numbers}", today) if known else None)
        if not query:
            raise SafetyError("번호를 읽지 못했습니다. 번호는 `72 222` 또는 `72~80`, 날짜는 `12/28`처럼 적어 주세요.")
        texts = await missing_answer(bot, query) if missing else zone_text(query, await look_up(bot, query))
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
    if not link and (missing := missing_query(message.content, today_kst().date())):
        async with message.channel.typing():
            texts = await missing_answer(bot, missing)
        for text in texts:
            await message.channel.send(text, allowed_mentions=discord.AllowedMentions.none())
        return True
    query = None if link else zone_query(message.content, today_kst().date())
    if not link and not query:
        return False
    user_id, safety = message.author.id, bot.safety
    if link:
        if not bot.is_admin_id(user_id):
            raise SafetyError("그레이존 시트는 관리자만 등록할 수 있습니다.")
        async with message.channel.typing():
            result = await read_sheet(safety.session, link[1], today_kst().date(), [])
        safety.set_zone_sheet(link[1])
        await message.channel.send(
            f"### ✅ 그레이존 시트를 등록했습니다\n탭 **{len(result['tabs'])}개**를 읽었습니다.\n"
            "이제 `12/28 222`처럼 **날짜와 번호**를 보내세요. 번호는 여러 개도 됩니다.\n명단을 그대로 붙여 넣어도 됩니다.\n"
            "-# 대원들도 같이 쓸 수 있습니다."
        )
        return True
    async with message.channel.typing():
        result = await look_up(bot, query)
    for text in zone_text(query, result):
        await message.channel.send(text, allowed_mentions=discord.AllowedMentions.none())
    if not query.lines:
        return True

    def make(status: str) -> str:
        return "```\n" + fill_roster(query, result, status)[0].replace("`", "'") + "\n```"

    # 아직 오지 않은 날의 일은 완료라고 쓰지 않는다.
    status = NORMAL if query.day > today_kst().date() else MORNING
    if fill_roster(query, result, status)[1]:
        if len(make(MORNING)) > 2000:
            raise SafetyError("명단이 길어서 채운 글을 보낼 수 없습니다. 둘로 나눠서 보내 주세요.")
        view = RosterView(user_id, make)
        view.message = await message.channel.send(make(status), view=view)
    elif not all(done for *_, done in roster_rows(query.lines)):
        await message.channel.send("✏️ 정상으로 확인된 번호가 없어서 양식은 채우지 않았습니다.")
    return True
