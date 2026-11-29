"""Authenticated reports built from the same database filters as the journals."""
from datetime import datetime, timezone
from io import BytesIO
import os
import re
from pathlib import Path
from xml.sax.saxutils import escape

MAX_ROWS = 10000
_XML_UNSAFE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")


def report_text(value):
    return _XML_UNSAFE.sub("�", str(value))
STATUS_NAMES = {"detected": "Обнаружено", "fixed": "Зафиксировано", "cured": "Устранено",
                "review": "Нужна проверка", "dismissed": "Отклонено", "completed": "Завершено", "open": "На парковке"}
REVIEW_REASON_NAMES = {
    "plate_unverified": "Номер автомобиля не подтверждён точными повторными чтениями; начисление не выполнено.",
}
VIOLATION_COLUMNS = [("id", "ID"), ("plate", "Номер / кандидат OCR"), ("plate_valid", "Номер подтверждён"),
    ("camera_id", "Камера"), ("zone", "Зона"), ("status", "Статус"), ("detected_t", "Обнаружено UTC"),
    ("fixed_t", "Зафиксировано UTC"), ("cleared_t", "Устранено UTC"), ("review_reason", "Причина проверки")]
PARKING_COLUMNS = [("id", "ID"), ("plate", "Номер / кандидат OCR"), ("plate_valid", "Номер подтверждён"),
    ("camera_id", "Камера"), ("zone", "Зона"), ("status", "Статус"), ("enter_t", "Въезд / первое наблюдение UTC"),
    ("exit_t", "Выезд UTC"), ("duration_sec", "Длительность, с"), ("amount", "Сумма, ₸"),
    ("review_reason", "Причина проверки")]


def utc(value):
    return datetime.fromtimestamp(value, timezone.utc).strftime("%Y-%m-%d %H:%M:%S") if value is not None else ""


def value(row, key):
    item = row.get(key)
    if key.endswith("_t"):
        return utc(item)
    if key == "status":
        return STATUS_NAMES.get(item, item or "")
    if key == "plate_valid":
        return "Да" if item == 1 else "Нет"
    if key == "review_reason":
        return report_text(REVIEW_REASON_NAMES.get(item, item or ""))
    return report_text(item) if isinstance(item, str) else item if item is not None else ""


def columns(table):
    return VIOLATION_COLUMNS if table == "violations" else PARKING_COLUMNS


def title(table):
    return "Yellow Line Guard — журнал событий" if table == "violations" else "Smart Parking — журнал парковок"


def metadata(table, rows, filters):
    return [("Отчёт", title(table)), ("Создан UTC", utc(datetime.now(timezone.utc).timestamp())),
            ("Начало UTC (включительно)", utc(filters.get("from_t")) or "Без ограничения"),
            ("Конец UTC (исключительно)", utc(filters.get("to_t")) or "Без ограничения"),
            ("Камера", filters.get("camera_id") or "Все"), ("Поиск номера", filters.get("q") or "—"),
            ("Статус", STATUS_NAMES.get(filters.get("status"), filters.get("status")) or "Все"),
            ("Записей", len(rows)),
            ("Сумма завершённых парковок, ₸", sum((r.get("amount") or 0) for r in rows if r.get("status") == "completed") if table == "parkings" else "—"),
            ("Примечание", "Материалы для проверки сотрудником. Система не выносит штраф. При entry_not_observed время означает первое наблюдение, не подтверждённый въезд.")]


def xlsx(table, rows, filters):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter

    book = Workbook()
    sheet = book.active
    sheet.title = "События"
    fields = columns(table)
    sheet.append([label for _, label in fields])
    for row in rows:
        sheet.append([value(row, key) for key, _ in fields])
    info = book.create_sheet("Параметры")
    for pair in metadata(table, rows, filters):
        info.append([report_text(item) if isinstance(item, str) else item for item in pair])
    for page in (sheet, info):
        # Every external string is literal text, even '=...', '+...' and URLs.
        for row in page:
            for cell in row:
                if isinstance(cell.value, str):
                    cell.value = report_text(cell.value)
                    cell.data_type = "s"
        for cell in page[1]:
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = PatternFill("solid", fgColor="184D47")
        page.freeze_panes = "A2"
    sheet.auto_filter.ref = sheet.dimensions
    for index, (key, _) in enumerate(fields, 1):
        sheet.column_dimensions[get_column_letter(index)].width = 24 if key != "review_reason" else 45
    info.column_dimensions["A"].width = 35
    info.column_dimensions["B"].width = 85
    out = BytesIO()
    book.save(out)
    return out.getvalue()


def report_font():
    configured = os.environ.get("ULYTAU_REPORT_FONT")
    candidates = [configured] if configured else [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        str(Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts" / "arial.ttf"),
        "/System/Library/Fonts/Supplemental/Arial.ttf",
    ]
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return candidate
    raise ValueError("Для PDF нужен шрифт с кириллицей: задайте ULYTAU_REPORT_FONT или установите DejaVu Sans")


def pdf(table, rows, filters):
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, LongTable, TableStyle

    # Register a local Unicode font. No data or fonts are fetched from a network.
    font = "UlytauReport"
    if font not in pdfmetrics.getRegisteredFontNames():
        pdfmetrics.registerFont(TTFont(font, report_font()))
    out = BytesIO()
    doc = SimpleDocTemplate(out, pagesize=landscape(A4), leftMargin=28, rightMargin=28,
                            topMargin=28, bottomMargin=32, title=title(table), author="Ulytau AI")
    regular = ParagraphStyle("body", fontName=font, fontSize=8, leading=11)
    heading = ParagraphStyle("heading", parent=regular, fontSize=16, leading=21, spaceAfter=12)
    cell_style = ParagraphStyle("cell", parent=regular, fontSize=7, leading=10, wordWrap="CJK")
    story = [Paragraph(escape(title(table)), heading)]
    for key, item in metadata(table, rows, filters):
        story.append(Paragraph(escape(report_text(f"{key}: {item}")), regular))
    story.append(Spacer(1, 14))
    # Full record data including reasons is present; text wraps across rows/pages.
    fields = columns(table)
    grid = [[Paragraph(escape(label), cell_style) for _, label in fields]]
    for row in rows:
        grid.append([Paragraph(escape(str(value(row, key))), cell_style) for key, _ in fields])
    if not rows:
        story.append(Paragraph("Событий по выбранным условиям нет.", regular))
    else:
        widths = [28 if key == "id" else 52 if key == "plate_valid" else 112 if key == "review_reason" else 74 for key, _ in fields]
        factor = doc.width / sum(widths)
        grid_table = LongTable(grid, colWidths=[w * factor for w in widths], repeatRows=1)
        grid_table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#DDEDE9")),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F4F7F7")]),
            ("GRID", (0, 0), (-1, -1), .25, colors.HexColor("#C4D1D1")),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("LEFTPADDING", (0, 0), (-1, -1), 5), ("RIGHTPADDING", (0, 0), (-1, -1), 5),
            ("TOPPADDING", (0, 0), (-1, -1), 6), ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
        ]))
        story.append(grid_table)
    def footer(canvas, document):
        canvas.setFont(font, 8)
        canvas.drawRightString(document.pagesize[0] - 28, 18, f"Страница {document.page}")
    doc.build(story, onFirstPage=footer, onLaterPages=footer)
    return out.getvalue()
