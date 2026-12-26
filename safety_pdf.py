"""업무일지 PDF 만들기.

글꼴과 PDF 라이브러리가 메모리를 약 50MB 쓰므로 봇 안에서 import하지 않고
`python safety_pdf.py`로 따로 실행한다. 표준 입력으로 JSON을 받아 표준 출력으로 PDF를 낸다.
"""
import json
import sys
from pathlib import Path

from fpdf import FPDF

FONTS = Path(__file__).parent / "fonts"
PAGE = (105, 187)  # 휴대폰 화면 비율. 확대하지 않아도 읽힌다.
MARGIN = 7
LINE = 0.56  # 글자 크기(pt)에 곱하면 줄 높이(mm)
DAY_HEIGHT = 4 + 12.5 * LINE + 3.2
DARK, GRAY, ACCENT, PALE = (34, 34, 34), (120, 120, 120), (196, 120, 0), (255, 243, 214)


class JournalPDF(FPDF):
    def __init__(self, title: str):
        super().__init__(format=PAGE)
        self.set_margins(MARGIN, MARGIN, MARGIN)
        self.set_auto_page_break(True, margin=11)
        self.add_font("Nanum", "", FONTS / "NanumGothic-Regular.ttf")
        self.add_font("Nanum", "B", FONTS / "NanumGothic-Bold.ttf")
        self.set_title(title)
        self.supported = set(self.fonts["nanum"].cmap)

    def footer(self):
        self.set_y(-9)
        self.set_font("Nanum", "", 7.5)
        self.set_text_color(*GRAY)
        self.cell(0, 5, f"{self.page_no()} / {{nb}}", align="C")

    def clean(self, text: str) -> str:
        return "".join(char for char in text if char == "\n" or ord(char) in self.supported)

    def write_text(self, text: str, size: float, bold: bool = False, color=DARK, fill=None):
        self.set_font("Nanum", "B" if bold else "", size)
        self.set_text_color(*color)
        if fill:
            self.set_fill_color(*fill)
        self.multi_cell(
            PAGE[0] - 2 * MARGIN, size * LINE, self.clean(text), align="L", fill=bool(fill),
            new_x="LMARGIN", new_y="NEXT", padding=(1.6, 2) if fill else 0,
        )

    def text_height(self, text: str, size: float, bold: bool = False) -> float:
        self.set_font("Nanum", "B" if bold else "", size)
        return self.multi_cell(
            PAGE[0] - 2 * MARGIN, size * LINE, self.clean(text), align="L", dry_run=True, output="HEIGHT"
        )


def draw_entry(pdf: JournalPDF, entry: dict) -> None:
    pdf.ln(3)
    pdf.write_text(f"{entry['number']}. {entry['title']}", 12.5, bold=True)
    if entry["tags"]:
        pdf.write_text(" · ".join(entry["tags"]), 8.5, color=ACCENT)
    pdf.ln(0.8)
    for label, value in entry["fields"]:
        pdf.write_text(label, 8.5, bold=True, color=GRAY)
        pdf.write_text(value or "-", 11)
        pdf.ln(1)


def entry_height(pdf: JournalPDF, entry: dict) -> float:
    """The height draw_entry needs. Trial rendering would copy the whole document every time."""
    height = 3.8 + pdf.text_height(f"{entry['number']}. {entry['title']}", 12.5, bold=True)
    if entry["tags"]:
        height += 8.5 * LINE
    return height + sum(8.5 * LINE + pdf.text_height(value or "-", 11) + 1 for _, value in entry["fields"])


def build(data: dict) -> bytes:
    pdf = JournalPDF(data["title"])
    pdf.add_page()
    pdf.write_text(data["title"], 17, bold=True)
    pdf.write_text(data["summary"], 9.5, color=GRAY)
    for day in data["days"]:
        for index, entry in enumerate(day["entries"]):
            # 한 건이 두 쪽에 걸치지 않게 하고, 날짜 제목은 첫 건과 붙여 둔다.
            needed = entry_height(pdf, entry) + (DAY_HEIGHT if index == 0 else 1.5) + 1
            if pdf.get_y() + needed > pdf.page_break_trigger and pdf.get_y() > MARGIN + 20:
                pdf.add_page()
            elif index:
                pdf.ln(1.5)
                pdf.set_draw_color(225, 225, 225)
                pdf.line(MARGIN, pdf.get_y(), PAGE[0] - MARGIN, pdf.get_y())
            if index == 0:
                pdf.ln(4)
                pdf.write_text(day["label"], 12.5, bold=True, fill=PALE)
            draw_entry(pdf, entry)
    return bytes(pdf.output())


if __name__ == "__main__":
    sys.stdout.buffer.write(build(json.loads(sys.stdin.buffer.read().decode("utf-8"))))
