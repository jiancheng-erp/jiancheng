import math
import re
from io import BytesIO

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, Side
from openpyxl.worksheet.properties import PageSetupProperties

from logger import logger

THIN = Side(style="thin")
BORDER = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)
CENTER = Alignment(horizontal="center", vertical="center", wrap_text=True)
LEFT = Alignment(horizontal="left", vertical="center", wrap_text=True)

# Column widths and row heights follow the production process card format (格式.xls)
COLUMN_WIDTHS = {"A": 6.4, "B": 22.4, "C": 9.75, "D": 9.75, "E": 9.75, "F": 9.75, "G": 9.75, "H": 9.75}
TITLE_HEIGHT = 26
HEADER_HEIGHT = 19
ROW_HEIGHT = 15
LINE_HEIGHT = 13.5
CHARS_PER_LINE = 11
HEADER_ROWS = 3


def _style_range(ws, cell_range, font, alignment=CENTER):
    for row in ws[cell_range]:
        for cell in row:
            cell.font = font
            cell.alignment = alignment
            cell.border = BORDER


def _sheet_title(shoe_rid):
    # Excel sheet names cannot contain []:*?/\ and are limited to 31 characters
    title = re.sub(r"[\[\]:*?/\\]", "_", str(shoe_rid or "")).strip()
    return title[:31] or "Sheet1"


def _build_header(ws, title, shoe_rid):
    font = Font(name="宋体", size=11)
    ws.merge_cells("A1:H1")
    ws["A1"] = title
    _style_range(ws, "A1:H1", Font(name="宋体", size=18))
    ws.row_dimensions[1].height = TITLE_HEIGHT

    for row in (2, 3):
        ws.row_dimensions[row].height = HEADER_HEIGHT
    labels = {"A": "序号", "C": "型号", "D": shoe_rid, "E": "颜色", "G": "数量"}
    for col in "ACDEFGH":
        ws.merge_cells(f"{col}2:{col}3")
        ws[f"{col}2"] = labels.get(col)
    ws["B2"] = "组别"
    ws["B3"] = "工序"
    _style_range(ws, "A2:H3", font)


def _procedure_row_height(name):
    lines = max(1, math.ceil(len(name) / CHARS_PER_LINE))
    return max(ROW_HEIGHT, lines * LINE_HEIGHT / 2)


def _build_procedures(ws, procedures, start_row=HEADER_ROWS + 1):
    id_font = Font(name="宋体", size=11)
    name_font = Font(name="宋体", size=10)
    for index, item in enumerate(procedures):
        top = start_row + index * 2
        bottom = top + 1
        name = str(item.get("procedure_name") or "")
        height = _procedure_row_height(name)
        ws.row_dimensions[top].height = height
        ws.row_dimensions[bottom].height = height
        ws.merge_cells(f"A{top}:A{bottom}")
        ws.merge_cells(f"B{top}:B{bottom}")
        ws[f"A{top}"] = item.get("row_id") or index + 1
        ws[f"B{top}"] = name
        _style_range(ws, f"A{top}:A{bottom}", id_font)
        _style_range(ws, f"B{top}:B{bottom}", name_font, LEFT)
        _style_range(ws, f"C{top}:H{bottom}", id_font)
    return start_row + len(procedures) * 2 - 1


def generate_excel_file(data: dict) -> BytesIO:
    logger.debug("Generating production process card")
    shoe_rid = data.get("shoe_rid", "")
    team = data.get("team", "")
    procedures = data.get("procedures", [])

    wb = Workbook()
    ws = wb.active
    ws.title = _sheet_title(shoe_rid)
    for col, width in COLUMN_WIDTHS.items():
        ws.column_dimensions[col].width = width

    _build_header(ws, f"{team}报账单", shoe_rid)
    last_row = _build_procedures(ws, procedures)

    # Keep the header on every printed page and fit the card to one page width
    ws.print_title_rows = f"1:{HEADER_ROWS}"
    ws.print_area = f"A1:H{max(last_row, HEADER_ROWS)}"
    ws.page_setup.orientation = "portrait"
    ws.page_setup.paperSize = ws.PAPERSIZE_A4
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0
    ws.sheet_properties.pageSetUpPr = PageSetupProperties(fitToPage=True)
    ws.print_options.horizontalCentered = True

    output = BytesIO()
    wb.save(output)
    output.seek(0)
    return output
