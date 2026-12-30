"""그레이존 시트에서 날짜와 번호에 맞는 칸 찾기.

시트가 크면 메모리를 많이 쓰므로 봇 안에서 import하지 않고 `python safety_sheet.py 2026-12-28 222,199`로
따로 실행한다. 번호 대신 `team 제이케이|JK`를 주면 그 업체가 그날 입력한 줄을 모두 찾는다. 표준 입력으로 xlsx를 받아 표준 출력으로 JSON을 낸다. 뜻은 판단하지 않고 칸 내용만 돌려준다.
"""
import colorsys
import importlib
import io
import json
import re
import sys
import zipfile
from datetime import date, datetime, timedelta

MAX_ROWS = 20_000
MAX_CELLS = 300_000
RECENT_DAYS = 14  # 우리가 맡던 번호인지 볼 때 거슬러 올라가는 날
MAX_UNPACKED = 200 * 1024 * 1024
DATE_RE = re.compile(
    r"^\D{0,3}(?:(\d{4}|\d{2})\s*[-./년]\s*)?(\d{1,2})\s*(?:[-./]|월)\s*(\d{1,2})\s*일?\.?\s*(?:\(?[월화수목금토일](?:요일)?\)?)?(?:$|\s)"
)
NUMBER_RE = re.compile(r"^(?:no\.?|#|gz|그레이존)?[\s-]*0*(\d{1,4})\s*번?\s*(?:$|[(\n])", re.IGNORECASE)


def as_date(value, year: int) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    match = DATE_RE.match(value.strip()) if isinstance(value, str) else None
    if not match:
        return None
    found, month, day = match.groups()
    found = int(found) if found else year
    try:
        return date(found + 2000 if found < 100 else found, int(month), int(day))
    except ValueError:
        return None


def tab_date(name: str, year: int) -> date | None:
    match = re.fullmatch(r"\D*(\d{2})(\d{2})\D*", name)  # 1228
    return as_date(f"{match[1]}/{match[2]}" if match else name, year)


def as_number(value) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return int(value) if value == int(value) else None
    match = NUMBER_RE.match(value.strip()) if isinstance(value, str) else None
    return int(match[1]) if match else None


def color_name(rgb) -> str:
    """A plain color word for a filled cell. White and unknown colors give nothing."""
    if not isinstance(rgb, str) or not re.fullmatch(r"[0-9A-Fa-f]{8}", rgb):
        return ""
    hue, light, strong = colorsys.rgb_to_hls(*(int(rgb[at:at + 2], 16) / 255 for at in (2, 4, 6)))
    if light > 0.97:
        return ""
    if strong < 0.12 or light < 0.08:
        return "검은색" if light < 0.2 else "회색"
    for limit, name in ((15, "빨간색"), (42, "주황색"), (70, "노란색"), (170, "초록색"), (260, "파란색"), (330, "보라색")):
        if hue * 360 < limit:
            return name
    return "빨간색"


def show(value) -> str:
    if value is None:
        return ""
    if isinstance(value, (datetime, date)):
        return f"{value.month}/{value.day}"
    if isinstance(value, float) and value == int(value):
        value = int(value)
    return " ".join(str(value).split())


def describe(cells: dict, places) -> str:
    parts = []
    for place in places:
        value, color = cells.get(place, (None, ""))
        text = show(value)
        if text or color:
            parts.append(f"{text} ({color} 칸)".strip() if color else text)
    return " · ".join(parts)


def search(cells: dict, year: int, target: date, numbers: list[int], whole: bool, month: int | None = None) -> dict:
    """Find each number for one day. `whole` means the tab itself is that day."""
    wanted, dates = set(numbers), {}
    places: dict[int, list] = {}
    rows: dict[int, list[int]] = {}
    for row, column in sorted(cells):
        rows.setdefault(row, []).append(column)
        value = cells[row, column][0]
        if found := as_date(value, year):
            dates[row, column] = found
        elif (number := as_number(value)) in wanted:
            places.setdefault(number, []).append((row, column))

    if not dates and month == target.month:
        # "12월" 탭에 1, 2, 3 ... 31로만 적힌 날짜 줄이나 칸
        for along in (0, 1):
            lines: dict[int, dict] = {}
            for place, (value, _) in cells.items():
                if (number := as_number(value)) and number <= 31:
                    lines.setdefault(place[along], {}).setdefault(number, place)
            days = max(lines.values(), key=len, default={})
            if len(days) >= 20:
                dates = {place: date(target.year, month, day) for day, place in days.items() if day <= 28 or day == target.day}
                break

    def row_text(row: int) -> str:
        return describe(cells, [(row, column) for column in rows[row]])

    found: dict[int, list[str]] = {}
    for number, spots in places.items():
        lines = []
        for row, column in spots:
            if whole:
                lines.append(row_text(row))
                continue
            same_row = [day for (r, _), day in dates.items() if r == row]
            if same_row and len(set(same_row)) == 1:
                if same_row[0] == target:
                    lines.append(row_text(row))  # 한 줄에 날짜와 번호가 같이 있는 목록
                continue
            for (r, c), day in dates.items():
                if day != target:
                    continue
                across = sorted(col for (other, col) in dates if other == r)
                down = sorted(line for (line, col) in dates if col == c)
                if r < row and c != column and len(across) > 1:
                    # 날짜가 가로로 있는 표. 날짜 칸이 합쳐져 있으면 다음 날짜 전까지가 그날이다.
                    end = next((col for col in across if col > c), c + 1)
                    if c < column < end:
                        lines.append(row_text(row))  # 날짜마다 번호 칸이 따로 있는 표
                    elif c > column:
                        lines.append(describe(cells, [(row, col) for col in range(c, end)]))
                elif r > row and c < column and len(down) > 1:
                    # 날짜가 세로로 있고 번호가 맨 위에 있는 표
                    end = next((line for line in down if line > r), r + 1)
                    lines.append(describe(cells, [(line, column) for line in range(r, end)]))
                elif r < row and len(across) == 1 and not any(
                    r < other < row and len({col for (line, col) in dates if line == other}) == 1 for other, _ in dates
                ):
                    lines.append(row_text(row))  # 날짜 제목 아래에 번호가 이어지는 표
        found[number] = list(dict.fromkeys(lines))
    return found


def form_columns(header) -> dict[str, int] | None:
    """Columns of a Google Forms answer sheet: one answer in each row, newest at the bottom."""
    columns: dict[str, int] = {}
    for at, value in enumerate(header):
        name = re.sub(r"\s", "", str(value or ""))
        for key, pattern in (
            ("number", r"TBM.*(넘버|번호)|^\W*\d*\W*(넘버|번호)"), ("status", r"진행|취소|여부"), ("team", r"소속|업체|회사"),
            ("sent", r"타임스탬프|Timestamp"), ("day", r"날짜|일자|작업일"),
            ("site", r"현장|구역|라인|위치|장소"), ("name", r"이름|성명|성함"),
        ):
            if key not in columns and re.search(pattern, name, re.IGNORECASE):
                columns[key] = at
                break
    return columns if {"number", "status"} <= columns.keys() and columns.keys() & {"sent", "day"} else None


def tidy(value):
    """The value as openpyxl gives it: None for an empty cell, and midnight still a datetime."""
    if value == "":
        return None
    return datetime(value.year, value.month, value.day) if type(value) is date else value


def search_form(rows, columns: dict[str, int], target: date, numbers: list[int]) -> tuple[dict, dict, dict]:
    """Every different answer of each team for the day, oldest first, the last day each number was answered,
    and the sheet row of each answer.

    Nothing is dropped, so a cancellation can never be hidden by another answer.
    """
    wanted = set(numbers)
    answers: dict[int, dict] = {}
    last: dict[int, date] = {}

    def get(row, key: str):
        at = columns.get(key)
        return tidy(row[at]) if at is not None and at < len(row) else None

    at_number, known = columns["number"], {}  # 같은 번호 칸은 한 번만 해석한다. 4만 줄을 느린 호스팅에서 읽기 때문이다.
    for line, row in enumerate(rows, 2):  # 1번 줄은 제목이다.
        value = row[at_number] if at_number < len(row) else None
        hits = known.get((type(value), value))
        if hits is None:
            if isinstance(value, str) and re.fullmatch(r"[\d\s,./번]+", value):
                hits = wanted & set(map(int, re.findall(r"\d+", value)))  # "213, 214"처럼 한 칸에 여러 번호
            else:
                hits = wanted & {as_number(value)}
            known[type(value), value] = hits
        if not hits:
            continue
        sent = get(row, "sent")
        day = as_date(get(row, "day"), target.year) or as_date(sent, target.year)
        for number in hits:
            if day and day <= target:
                last[number] = max(day, last.get(number, day))
            answers.setdefault(number, {})
            if day == target:
                team = show(get(row, "team"))
                status, site = show(get(row, "status")) or "(빈칸)", show(get(row, "site"))
                parts = [status, site, team]
                if isinstance(sent, datetime):
                    parts.append(f"{sent:%m/%d %H:%M}" if sent.date() != target else f"{sent:%H:%M}")
                order = sent if isinstance(sent, datetime) else datetime.min
                key = (team, site, re.sub(r"\s", "", status))
                if key not in answers[number] or answers[number][key][0] <= order:
                    answers[number][key] = (order, " · ".join(part for part in parts if part), line)
    return (
        {number: [text for _, text, _ in sorted(lines.values())] for number, lines in answers.items()},
        {number: show(day) for number, day in last.items()},
        {number: [line for *_, line in sorted(lines.values())] for number, lines in answers.items()},
    )


class FastSheet:
    """A tab read with calamine, about ten times faster than openpyxl. The values still need tidy()."""

    def __init__(self, sheet):
        self.sheet, self.title, self.sheet_state = sheet, sheet.name, "visible"

    def iter_rows(self, values_only=True):
        rows = self.sheet.iter_rows()
        header = next(rows, None)
        if header is None:
            return
        header = tuple(map(tidy, header))
        yield header
        sent = (form_columns(header) or {}).get("sent")
        for row in rows:
            if sent is not None and type(row[sent]) in (float, int):
                raise ValueError  # 시각을 날짜로 읽지 못했다. 날짜가 틀리면 안 되므로 openpyxl로 다시 읽는다.
            yield row


def fast_sheets(data: bytes) -> list[FastSheet]:
    from python_calamine import CalamineWorkbook, SheetTypeEnum, SheetVisibleEnum

    book = CalamineWorkbook.from_filelike(io.BytesIO(data))
    return [
        FastSheet(book.get_sheet_by_name(sheet.name, load_merged_cells=False)) for sheet in book.sheets_metadata
        if sheet.visible == SheetVisibleEnum.Visible and sheet.typ == SheetTypeEnum.WorkSheet
    ]


def read_fast(data: bytes, read) -> dict | None:
    """The result of read(sheets) when the file is a form sheet. None means openpyxl has to read it."""
    check_unpacked(data)
    try:
        result = read(fast_sheets(data))
    except (KeyboardInterrupt, SystemExit):
        raise
    except BaseException:  # 부품이 없거나 멈추면(Rust panic 포함) 원래 방식으로 읽는다.
        return None
    return {**result, "fast": True} if result["form"] else None


def team_entries(sheets, target: date, team: str) -> dict:
    """Every row the team sent for the day, and what is needed to guess which numbers it missed.

    Names are given only for the team itself. Of other teams only the numbers are kept.
    """
    entries, unread, others = [], [], set()
    recent: dict[int, tuple[date, str]] = {}
    first = target - timedelta(days=RECENT_DAYS)
    form = named = False
    for sheet in sheets:
        rows = sheet.iter_rows(values_only=True)
        columns = form_columns(next(rows, ()))
        if not columns or "team" not in columns:
            continue
        form, named = True, named or "name" in columns
        for row in rows:
            at = columns.get("sent", len(row))
            if "day" not in columns and at < len(row) and isinstance(row[at], datetime) and not first <= row[at].date() <= target:
                continue  # 대부분의 옛 줄은 여기서 끝난다.
            cell = {key: tidy(row[at]) if at < len(row) else None for key, at in columns.items()}
            sent = cell.get("sent")
            day = as_date(cell.get("day"), target.year) or as_date(sent, target.year)
            if not day or not first <= day <= target:
                continue
            value = cell["number"]
            if isinstance(value, str) and re.fullmatch(r"[\d\s,./번]+", value):
                numbers = {int(number) for number in re.findall(r"\d+", value)}
            else:
                numbers = {as_number(value)} - {None}
            ours = re.search(team, re.sub(r"\s", "", show(cell["team"])), re.IGNORECASE)
            name = show(cell.get("name"))[:30]
            if not ours:
                others |= numbers if day == target else set()
            elif day < target:
                for number in numbers:
                    recent[number] = max((day, name), recent.get(number, (day, name)))
            else:
                if not numbers:
                    unread.append([name, show(value)[:40]])
                at = sent.strftime("%Y-%m-%d %H:%M") if isinstance(sent, datetime) else ""
                entries += [[number, name, at, show(cell["status"])[:60]] for number in sorted(numbers)]
    return {
        "form": form, "named": named, "entries": entries, "unread": unread, "others": sorted(others),
        "recent": {number: [show(day), name] for number, (day, name) in recent.items()},
    }


def read_tab(sheet, room: int) -> dict:
    cells, colors = {}, {}
    for row_number, row in enumerate(sheet.iter_rows(), 1):
        if row_number > MAX_ROWS or len(cells) >= room:
            break
        for column, cell in enumerate(row, 1):
            style = getattr(cell, "_style_id", None)
            if style is None:
                continue
            if style not in colors:
                fill = cell.fill
                colors[style] = color_name(fill.fgColor.rgb) if fill and fill.fill_type == "solid" else ""
            if cell.value is not None or colors[style]:
                cells[row_number, column] = (cell.value, colors[style])
    return cells


def check_unpacked(data: bytes) -> None:
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        if sum(item.file_size for item in archive.infolist()) > MAX_UNPACKED:
            raise MemoryError


def visible_sheets(data: bytes) -> list:
    from openpyxl import load_workbook

    check_unpacked(data)
    book = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    return [sheet for sheet in book.worksheets if sheet.sheet_state == "visible"]


def read_team(data: bytes, target: date, team: str) -> dict:
    return read_fast(data, lambda sheets: team_entries(sheets, target, team)) or team_entries(visible_sheets(data), target, team)


def read_book(data: bytes, target: date, numbers: list[int]) -> dict:
    return read_fast(data, lambda sheets: form_answers(sheets, target, numbers)) or read_slow(data, target, numbers)


def form_answers(sheets, target: date, numbers: list[int]) -> dict:
    found: dict[int, list[str]] = {}
    last: dict[int, str] = {}
    where: dict[int, list] = {}  # found와 같은 순서의 [탭, 줄 번호]
    form = False
    for sheet in sheets:
        rows = sheet.iter_rows(values_only=True)
        if columns := form_columns(next(rows, ())):
            form = True
            result, days_seen, places = search_form(rows, columns, target, numbers)
            last.update(days_seen)
            for number, lines in result.items():
                found[number] = found.get(number, []) + lines
                where.setdefault(number, []).extend([sheet.title, line] for line in places[number])
    return {
        "tabs": [sheet.title for sheet in sheets],
        "found": {str(number): [line[:1000] for line in lines] for number, lines in found.items()},
        "cut": False, "form": form, "last": last, "where": where,
    }


def read_slow(data: bytes, target: date, numbers: list[int]) -> dict:
    sheets = visible_sheets(data)
    answers = form_answers(sheets, target, numbers)
    if answers["form"]:
        return answers
    days = {sheet.title: tab_date(sheet.title, target.year) for sheet in sheets}
    today = [sheet for sheet in sheets if days[sheet.title] == target]
    others = [sheet for sheet in sheets if days[sheet.title] is None]
    found: dict[int, list[str]] = {}
    room, cut = MAX_CELLS, False
    for group in (today, others):
        for sheet in group:
            if room <= 0:
                break
            month = re.search(r"(?<!\d)(\d{1,2})\s*월", sheet.title)
            if month and int(month[1]) != target.month and group is others:
                continue
            cells = read_tab(sheet, room)
            cut = cut or (sheet.max_row or 0) > MAX_ROWS
            room -= len(cells)
            result = search(cells, target.year, target, numbers, group is today, int(month[1]) if month else None)
            for number, lines in result.items():
                kept = found.setdefault(number, [])
                kept += [line for line in lines if line not in kept]
        if any(found.values()):
            break
    return {
        "tabs": [sheet.title for sheet in sheets],
        "found": {str(number): [line[:1000] for line in lines] for number, lines in found.items()},
        "cut": cut or room <= 0,
        "form": False, "last": {}, "where": {},
    }


if __name__ == "__main__":
    try:
        import resource

        resource.setrlimit(resource.RLIMIT_AS, (400 * 1024 * 1024,) * 2)  # 시트가 커도 봇까지 멈추지 않게
    except (ImportError, ValueError, OSError):
        pass
    try:
        importlib.import_module("python_calamine")  # 시트가 오기 전에 미리 준비한다.
    except ImportError:
        pass
    target, sheet_data = date.fromisoformat(sys.argv[1]), sys.stdin.buffer.read()
    if sys.argv[2] == "team":
        result = read_team(sheet_data, target, sys.argv[3])
    else:
        result = read_book(sheet_data, target, [int(value) for value in sys.argv[2].split(",") if value])
    sys.stdout.write(json.dumps(result))
