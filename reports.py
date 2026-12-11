"""Готовые файлы для пользователя: перевод (Word), анализ ТН ВЭД (Excel и PDF)."""

import io
import os
import re
from datetime import datetime

from docx import Document
from docx.shared import Pt
from fpdf import FPDF
from fpdf.fonts import FontFace
from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from claude_calls import format_code

DISCLAIMER = (
    "Анализ подготовлен автоматически с проверкой по открытым справочникам ТН ВЭД. "
    "Окончательное решение о классификации товара принимает декларант. "
    "Для спорных товаров рекомендуется получить предварительное решение о классификации в КГД МФ РК."
)

# ================================================================ Word (перевод)


def _add_inline(par, text: str) -> None:
    for i, part in enumerate(re.split(r"\*\*(.+?)\*\*", text)):
        if part:
            par.add_run(part).bold = i % 2 == 1


def translation_docx(md: str, title: str) -> bytes:
    doc = Document()
    st = doc.styles["Normal"]
    st.font.name = "Arial"
    st.font.size = Pt(10.5)
    doc.add_heading(title, level=1)

    lines = md.replace("\r", "").split("\n")
    i = 0
    def cells(row: str) -> list[str]:
        return [c.strip() for c in row.strip().strip("|").split("|")]

    while i < len(lines):
        line = lines[i]
        if line.lstrip().startswith("|"):
            rows = []
            while i < len(lines) and lines[i].lstrip().startswith("|"):
                rows.append(lines[i])
                i += 1
            data = [cells(r) for r in rows if not re.fullmatch(r"[\s|:\-]+", r)]
            if not data:
                continue
            ncol = max(len(r) for r in data)
            t = doc.add_table(rows=len(data), cols=ncol)
            t.style = "Table Grid"
            for r, row in enumerate(data):
                for c in range(ncol):
                    cell = t.cell(r, c)
                    cell.text = ""
                    p = cell.paragraphs[0]
                    _add_inline(p, row[c] if c < len(row) else "")
                    if r == 0:
                        for run in p.runs:
                            run.bold = True
            doc.add_paragraph()
            continue
        m = re.match(r"^(#{1,6})\s+(.*)", line)
        if m:
            doc.add_heading(m.group(2).strip(), level=2 if len(m.group(1)) <= 2 else 3)
        elif re.fullmatch(r"\s*(---|\*\*\*)\s*", line):
            pass
        elif re.match(r"^\s*[-*]\s+", line):
            _add_inline(doc.add_paragraph(style="List Bullet"), re.sub(r"^\s*[-*]\s+", "", line))
        elif line.strip():
            _add_inline(doc.add_paragraph(), line)
        i += 1

    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


# ================================================================ Excel (ТН ВЭД)

COLUMNS = [
    ("№", 5, None),
    ("Товар", 28, "name"),
    ("Код в документе", 14, "source_code"),
    ("Код ТН ВЭД ЕАЭС", 16, "tnved_code"),
    ("Наименование по ТН ВЭД", 34, "tnved_name"),
    ("Уверенность", 12, "confidence"),
    ("Сверка с кодом документа", 16, "source_verdict"),
    ("Обоснование (ОПИ)", 60, "reasoning"),
    ("Учтённые признаки товара", 36, "description_used"),
    ("Альтернативные коды", 40, "alternatives"),
    ("Пошлина ЕТТ ЕАЭС", 16, "duty"),
    ("Ставка подтверждена", 12, "duty_confirmed"),
    ("НДС (РК)", 12, "vat"),
    ("Документы и меры", 40, "permits"),
    ("Риски", 40, "risks"),
    ("Что уточнить", 36, "clarify"),
]

FILL = {
    "высокая": "D9F2DF", "средняя": "FFF1CC", "низкая": "F9D6D2",
    "совпадает": "D9F2DF", "спорно": "FFF1CC", "не совпадает": "F9D6D2",
}


def _cell_value(item: dict, key: str | None, n: int):
    if key is None:
        return n
    v = item.get(key, "")
    if key in ("tnved_code", "source_code"):
        return format_code(v) if v else "—"
    if key == "duty_confirmed":
        return "да" if v else "нет — проверить"
    return v or "—"


def tnved_xlsx(result: dict, title: str) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "Коды ТН ВЭД"
    thin = Side(style="thin", color="B7B2AA")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    wrap = Alignment(wrap_text=True, vertical="top")

    ws["A1"] = title
    ws["A1"].font = Font(bold=True, size=14)
    ws["A2"] = f"Дата: {datetime.now():%d.%m.%Y %H:%M}"
    ws["A2"].font = Font(color="6B655D")

    hdr = 4
    for c, (name, width, _) in enumerate(COLUMNS, 1):
        cell = ws.cell(hdr, c, name)
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="C8371E")
        cell.alignment = Alignment(wrap_text=True, vertical="center", horizontal="center")
        cell.border = border
        ws.column_dimensions[get_column_letter(c)].width = width
    ws.row_dimensions[hdr].height = 32

    for n, item in enumerate(result["items"], 1):
        r = hdr + n
        for c, (_, _, key) in enumerate(COLUMNS, 1):
            cell = ws.cell(r, c, _cell_value(item, key, n))
            cell.alignment = wrap
            cell.border = border
            if key == "tnved_code":
                cell.font = Font(bold=True)
            if key in ("confidence", "source_verdict") and item.get(key) in FILL:
                cell.fill = PatternFill("solid", fgColor=FILL[item[key]])
            if key == "duty_confirmed" and not item.get(key):
                cell.fill = PatternFill("solid", fgColor=FILL["спорно"])

    ws.freeze_panes = ws.cell(hdr + 1, 3)
    ws.auto_filter.ref = f"A{hdr}:{get_column_letter(len(COLUMNS))}{hdr + len(result['items'])}"

    s = wb.create_sheet("Итог")
    s.column_dimensions["A"].width = 110
    s["A1"] = "Итог анализа"
    s["A1"].font = Font(bold=True, size=14)
    s["A3"] = result.get("summary") or "—"
    s["A3"].alignment = wrap
    s["A5"] = DISCLAIMER
    s["A5"].alignment = wrap
    s["A5"].font = Font(italic=True, color="6B655D")

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


# ================================================================ PDF (ТН ВЭД)

FONT_DIRS = [
    os.environ.get("FONT_DIR", ""),
    "/usr/share/fonts/truetype/dejavu",
    "/usr/share/fonts/dejavu",
    os.path.join(os.path.dirname(__file__), "fonts"),
]


def _font_paths() -> tuple[str, str]:
    for d in FONT_DIRS:
        reg, bold = os.path.join(d, "DejaVuSans.ttf"), os.path.join(d, "DejaVuSans-Bold.ttf")
        if d and os.path.exists(reg) and os.path.exists(bold):
            return reg, bold
    raise RuntimeError("Не найден шрифт DejaVuSans для PDF. Установите пакет fonts-dejavu-core.")


class _PDF(FPDF):
    def footer(self):
        self.set_y(-12)
        self.set_font("DejaVu", size=8)
        self.set_text_color(120, 114, 106)
        self.cell(0, 8, f"Стр. {self.page_no()}/{{nb}}", align="C")


def _clean(s) -> str:
    # убираем символы, которых нет в шрифте (например, иероглифы), чтобы не было «квадратиков»
    return re.sub(r"[⺀-鿿豈-﫿\U00020000-\U0002FFFF]+", "", str(s or "—")).strip() or "—"


def tnved_pdf(result: dict, title: str) -> bytes:
    reg, bold = _font_paths()
    pdf = _PDF(orientation="P", unit="mm", format="A4")
    pdf.add_font("DejaVu", "", reg)
    pdf.add_font("DejaVu", "B", bold)
    pdf.set_auto_page_break(True, margin=16)
    pdf.set_margins(14, 14, 14)
    pdf.alias_nb_pages()
    pdf.add_page()

    red = (200, 55, 30)
    pdf.set_font("DejaVu", "B", 16)
    pdf.multi_cell(0, 8, _clean(title), new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("DejaVu", size=9)
    pdf.set_text_color(107, 101, 93)
    pdf.cell(0, 6, f"Дата: {datetime.now():%d.%m.%Y %H:%M}", new_x="LMARGIN", new_y="NEXT")
    pdf.set_text_color(0, 0, 0)
    pdf.ln(3)

    head = FontFace(emphasis="BOLD", color=(255, 255, 255), fill_color=red)

    # Сводная таблица
    pdf.set_font("DejaVu", "B", 12)
    pdf.cell(0, 7, "Сводка по товарам", new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("DejaVu", size=8.5)
    with pdf.table(col_widths=(8, 50, 28, 26, 30, 40), headings_style=head, line_height=4.6,
                   text_align=("CENTER", "LEFT", "LEFT", "CENTER", "CENTER", "LEFT")) as t:
        t.row(["№", "Товар", "Код ТН ВЭД ЕАЭС", "Уверенность", "Сверка с документом", "Пошлина"])
        for n, it in enumerate(result["items"], 1):
            duty = _clean(it.get("duty")) + ("" if it.get("duty_confirmed") else " (не подтв.)")
            t.row([str(n), _clean(it.get("name")), format_code(it.get("tnved_code")),
                   _clean(it.get("confidence")), _clean(it.get("source_verdict")), duty])
    pdf.ln(4)

    # Итог
    pdf.set_font("DejaVu", "B", 12)
    pdf.cell(0, 7, "Итог", new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("DejaVu", size=9.5)
    pdf.multi_cell(0, 5, _clean(result.get("summary")), new_x="LMARGIN", new_y="NEXT")
    pdf.ln(3)

    # Подробно по каждому товару
    rows = [
        ("Код в документе", lambda it: format_code(it.get("source_code")) if it.get("source_code") else "—"),
        ("Наименование по ТН ВЭД", lambda it: it.get("tnved_name")),
        ("Уверенность", lambda it: it.get("confidence")),
        ("Сверка с документом", lambda it: it.get("source_verdict")),
        ("Учтённые признаки", lambda it: it.get("description_used")),
        ("Обоснование (ОПИ)", lambda it: it.get("reasoning")),
        ("Альтернативы", lambda it: it.get("alternatives")),
        ("Пошлина ЕТТ ЕАЭС", lambda it: f"{it.get('duty')} — {'подтверждена' if it.get('duty_confirmed') else 'не подтверждена, проверить'}"),
        ("НДС (РК)", lambda it: it.get("vat")),
        ("Документы и меры", lambda it: it.get("permits")),
        ("Риски", lambda it: it.get("risks")),
        ("Что уточнить", lambda it: it.get("clarify")),
    ]
    label = FontFace(emphasis="BOLD", fill_color=(246, 227, 222))
    for n, it in enumerate(result["items"], 1):
        if pdf.will_page_break(40):
            pdf.add_page()
        pdf.set_font("DejaVu", "B", 11.5)
        pdf.set_text_color(*red)
        pdf.multi_cell(0, 6, f"{n}. {_clean(it.get('name'))} — {format_code(it.get('tnved_code'))}",
                       new_x="LMARGIN", new_y="NEXT")
        pdf.set_text_color(0, 0, 0)
        pdf.ln(1)
        pdf.set_font("DejaVu", size=9)
        with pdf.table(col_widths=(46, 136), first_row_as_headings=False, line_height=4.8, text_align="LEFT") as t:
            for name, get in rows:
                r = t.row()
                r.cell(name, style=label)
                r.cell(_clean(get(it)))
        pdf.ln(4)

    pdf.set_font("DejaVu", size=8.5)
    pdf.set_text_color(107, 101, 93)
    pdf.multi_cell(0, 4.5, DISCLAIMER)
    return bytes(pdf.output())


# ================================================================ Графа 31 ДТ (Excel и PDF)

G31_DISCLAIMER = (
    "Описание подготовлено автоматически по присланным документам с учётом Порядка заполнения ДТ "
    "(Решение КТС № 257). Сведения в квадратных скобках [УТОЧНИТЬ] нужно заполнить по документам. "
    "Ответственность за достоверность сведений в ДТ несёт декларант."
)

G31_COLUMNS = [
    ("№", 5, None),
    ("Товар", 26, "name"),
    ("Код ТН ВЭД", 15, "tnved_code"),
    ("Текст графы 31 (готов к вставке)", 80, "g31_text"),
    ("Производитель", 22, "manufacturer"),
    ("Товарный знак", 16, "trademark"),
    ("Марка", 14, "brand"),
    ("Модель", 16, "model"),
    ("Артикул", 14, "article"),
    ("Количество", 16, "quantity"),
    ("Грузовые места", 22, "packages"),
    ("Признаки для классификации", 36, "classification_features"),
    ("Чего не хватает", 36, "missing"),
    ("Замечания", 36, "notes"),
]


def g31_xlsx(result: dict, title: str) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "Графа 31"
    thin = Side(style="thin", color="B7B2AA")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    wrap = Alignment(wrap_text=True, vertical="top")
    ws["A1"] = title
    ws["A1"].font = Font(bold=True, size=14)
    ws["A2"] = f"Дата: {datetime.now():%d.%m.%Y %H:%M}"
    ws["A2"].font = Font(color="6B655D")

    hdr = 4
    for c, (name, width, _) in enumerate(G31_COLUMNS, 1):
        cell = ws.cell(hdr, c, name)
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="C8371E")
        cell.alignment = Alignment(wrap_text=True, vertical="center", horizontal="center")
        cell.border = border
        ws.column_dimensions[get_column_letter(c)].width = width
    ws.row_dimensions[hdr].height = 32

    warn = PatternFill("solid", fgColor=FILL["спорно"])
    for n, it in enumerate(result["items"], 1):
        r = hdr + n
        for c, (_, _, key) in enumerate(G31_COLUMNS, 1):
            v = n if key is None else (format_code(it.get(key)) if key == "tnved_code" and it.get(key) else (it.get(key) or "—"))
            cell = ws.cell(r, c, v)
            cell.alignment = wrap
            cell.border = border
            if key == "g31_text":
                cell.font = Font(name="Arial", size=10)
            if isinstance(v, str) and "УТОЧНИТЬ" in v.upper():
                cell.fill = warn
    ws.freeze_panes = ws.cell(hdr + 1, 3)

    s = wb.create_sheet("Итог")
    s.column_dimensions["A"].width = 110
    s["A1"] = "Общие замечания"
    s["A1"].font = Font(bold=True, size=14)
    s["A3"] = result.get("summary") or "—"
    s["A3"].alignment = wrap
    s["A5"] = G31_DISCLAIMER
    s["A5"].alignment = wrap
    s["A5"].font = Font(italic=True, color="6B655D")
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def g31_pdf(result: dict, title: str) -> bytes:
    reg, bold = _font_paths()
    pdf = _PDF(orientation="P", unit="mm", format="A4")
    pdf.add_font("DejaVu", "", reg)
    pdf.add_font("DejaVu", "B", bold)
    pdf.set_auto_page_break(True, margin=16)
    pdf.set_margins(14, 14, 14)
    pdf.alias_nb_pages()
    pdf.add_page()
    red = (200, 55, 30)

    pdf.set_font("DejaVu", "B", 16)
    pdf.multi_cell(0, 8, _clean(title), new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("DejaVu", size=9)
    pdf.set_text_color(107, 101, 93)
    pdf.cell(0, 6, f"Дата: {datetime.now():%d.%m.%Y %H:%M}", new_x="LMARGIN", new_y="NEXT")
    pdf.set_text_color(0, 0, 0)
    pdf.ln(2)
    if result.get("summary"):
        pdf.set_font("DejaVu", "B", 12)
        pdf.cell(0, 7, "Общие замечания", new_x="LMARGIN", new_y="NEXT")
        pdf.set_font("DejaVu", size=9.5)
        pdf.multi_cell(0, 5, _clean(result["summary"]), new_x="LMARGIN", new_y="NEXT")
        pdf.ln(3)

    label = FontFace(emphasis="BOLD", fill_color=(246, 227, 222))
    rows = [
        ("Производитель", "manufacturer"), ("Товарный знак", "trademark"), ("Марка", "brand"),
        ("Модель", "model"), ("Артикул", "article"), ("Количество", "quantity"),
        ("Грузовые места", "packages"), ("Признаки для классификации", "classification_features"),
        ("Чего не хватает", "missing"), ("Замечания", "notes"),
    ]
    for n, it in enumerate(result["items"], 1):
        if pdf.will_page_break(50):
            pdf.add_page()
        code = f" — {format_code(it.get('tnved_code'))}" if it.get("tnved_code") else ""
        pdf.set_font("DejaVu", "B", 11.5)
        pdf.set_text_color(*red)
        pdf.multi_cell(0, 6, f"{n}. {_clean(it.get('name'))}{code}", new_x="LMARGIN", new_y="NEXT")
        pdf.set_text_color(0, 0, 0)
        pdf.ln(1)
        # текст графы 31 — в рамке, как будет в декларации
        pdf.set_font("DejaVu", "B", 9)
        pdf.cell(0, 5, "Графа 31 — готовый текст:", new_x="LMARGIN", new_y="NEXT")
        pdf.set_font("DejaVu", size=9.5)
        pdf.set_fill_color(250, 248, 245)
        pdf.multi_cell(0, 5, _clean(it.get("g31_text")), border=1, fill=True, padding=2,
                       new_x="LMARGIN", new_y="NEXT")
        pdf.ln(2)
        pdf.set_font("DejaVu", size=9)
        with pdf.table(col_widths=(46, 136), first_row_as_headings=False, line_height=4.8, text_align="LEFT") as t:
            for name, key in rows:
                r = t.row()
                r.cell(name, style=label)
                r.cell(_clean(it.get(key)))
        pdf.ln(5)

    pdf.set_font("DejaVu", size=8.5)
    pdf.set_text_color(107, 101, 93)
    pdf.multi_cell(0, 4.5, G31_DISCLAIMER)
    return bytes(pdf.output())


# ================================================================ Пакет документов (опись + сверка)

def package_xlsx(result: dict, files: list[tuple[str, bytes]], title: str) -> bytes:
    wb = Workbook()
    thin = Side(style="thin", color="B7B2AA")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    wrap = Alignment(wrap_text=True, vertical="top")
    head_fill = PatternFill("solid", fgColor="C8371E")

    def table(ws, start_row: int, cols: list[tuple[str, int]], rows: list[list]) -> None:
        for c, (name, width) in enumerate(cols, 1):
            cell = ws.cell(start_row, c, name)
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = head_fill
            cell.alignment = Alignment(wrap_text=True, vertical="center", horizontal="center")
            cell.border = border
            ws.column_dimensions[get_column_letter(c)].width = width
        for r, row in enumerate(rows, start_row + 1):
            for c, v in enumerate(row, 1):
                cell = ws.cell(r, c, v)
                cell.alignment = wrap
                cell.border = border
        ws.freeze_panes = ws.cell(start_row + 1, 1)

    ws = wb.active
    ws.title = "Опись документов"
    ws["A1"] = title
    ws["A1"].font = Font(bold=True, size=14)
    ws["A2"] = f"Дата: {datetime.now():%d.%m.%Y %H:%M}"
    ws["A2"].font = Font(color="6B655D")

    def where(d):
        return "; ".join(
            f"файл {p['file']}, стр. {p['page_from']}" + (f"–{p['page_to']}" if p["page_to"] != p["page_from"] else "")
            for p in d.get("parts", [])
        ) or "—"

    rows = [[n, d["doc_type"], d.get("number") or "—", d.get("date") or "—", d.get("parties") or "—",
             (d.get("g44_code") or "—") + ("" if d.get("g44_code_confirmed") else " (проверить)"),
             d.get("language") or "—", where(d), d.get("key_data") or "—"]
            for n, d in enumerate(result["documents"], 1)]
    table(ws, 4, [("№", 5), ("Вид документа", 26), ("Номер", 16), ("Дата", 12), ("Стороны / кем выдан", 30),
                  ("Код для гр. 44", 14), ("Язык", 10), ("Где в пакете", 22), ("Ключевые сведения", 60)], rows)
    for r in range(5, 5 + len(rows)):
        if "(проверить)" in str(ws.cell(r, 6).value):
            ws.cell(r, 6).fill = PatternFill("solid", fgColor=FILL["спорно"])

    s = wb.create_sheet("Сверка")
    rows = [[c["field"], c["values"], c["status"]] for c in result.get("checks", [])]
    table(s, 1, [("Что сверяли", 28), ("Значения в документах", 90), ("Результат", 16)], rows)
    color = {"совпадает": FILL["совпадает"], "расхождение": FILL["не совпадает"], "нет данных": FILL["спорно"]}
    for r, c in enumerate(result.get("checks", []), 2):
        if c["status"] in color:
            s.cell(r, 3).fill = PatternFill("solid", fgColor=color[c["status"]])

    f = wb.create_sheet("Файлы")
    table(f, 1, [("Файл, отправленный в чат", 70)], [[name] for name, _ in files])

    t = wb.create_sheet("Итог")
    t.column_dimensions["A"].width = 110
    t["A1"] = "Каких документов не хватает"
    t["A1"].font = Font(bold=True, size=13)
    t["A2"] = result.get("missing_documents") or "—"
    t["A2"].alignment = wrap
    t["A4"] = "Что сделать до подачи ДТ"
    t["A4"].font = Font(bold=True, size=13)
    t["A5"] = result.get("conclusion") or "—"
    t["A5"].alignment = wrap
    t["A7"] = ("Разбор подготовлен автоматически. Коды видов документов с пометкой «проверить» сверьте "
               "с классификатором (Решение КТС № 378). Ответственность за сведения в ДТ несёт декларант.")
    t["A7"].alignment = wrap
    t["A7"].font = Font(italic=True, color="6B655D")

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


# ================================================================ общие помощники для новых отчётов

def _xl_table(ws, start_row: int, cols: list[tuple[str, int]], rows: list[list], fills: dict | None = None,
              fill_col: int | None = None) -> None:
    thin = Side(style="thin", color="B7B2AA")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    for c, (name, width) in enumerate(cols, 1):
        cell = ws.cell(start_row, c, name)
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="C8371E")
        cell.alignment = Alignment(wrap_text=True, vertical="center", horizontal="center")
        cell.border = border
        ws.column_dimensions[get_column_letter(c)].width = width
    for r, row in enumerate(rows, start_row + 1):
        for c, v in enumerate(row, 1):
            cell = ws.cell(r, c, v)
            cell.alignment = Alignment(wrap_text=True, vertical="top")
            cell.border = border
            if isinstance(v, float):
                cell.number_format = "#,##0.00"
            if isinstance(v, str) and "УТОЧНИТЬ" in v.upper():
                cell.fill = PatternFill("solid", fgColor=FILL["спорно"])
        if fills and fill_col and row[fill_col - 1] in fills:
            ws.cell(r, fill_col).fill = PatternFill("solid", fgColor=fills[row[fill_col - 1]])
    ws.freeze_panes = ws.cell(start_row + 1, 1)


def _xl_title(ws, title: str, sub: str = "") -> None:
    ws["A1"] = title
    ws["A1"].font = Font(bold=True, size=14)
    ws["A2"] = sub or f"Дата: {datetime.now():%d.%m.%Y %H:%M}"
    ws["A2"].font = Font(color="6B655D")


def _xl_text_sheet(wb, name: str, parts: list[tuple[str, str]]) -> None:
    s = wb.create_sheet(name)
    s.column_dimensions["A"].width = 110
    r = 1
    for head, text in parts:
        s.cell(r, 1, head).font = Font(bold=True, size=13)
        c = s.cell(r + 1, 1, text or "—")
        c.alignment = Alignment(wrap_text=True, vertical="top")
        r += 3


def _xl_bytes(wb) -> bytes:
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _pdf_doc(title: str, blocks: list[tuple], landscape: bool = False) -> bytes:
    """blocks: ('h', текст) | ('p', текст) | ('small', текст) | ('table', заголовки, ширины, строки)."""
    reg, bold = _font_paths()
    pdf = _PDF(orientation="L" if landscape else "P", unit="mm", format="A4")
    pdf.add_font("DejaVu", "", reg)
    pdf.add_font("DejaVu", "B", bold)
    pdf.set_auto_page_break(True, margin=16)
    pdf.set_margins(12, 12, 12)
    pdf.alias_nb_pages()
    pdf.add_page()
    pdf.set_font("DejaVu", "B", 15)
    pdf.multi_cell(0, 8, _clean(title), new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("DejaVu", size=9)
    pdf.set_text_color(107, 101, 93)
    pdf.cell(0, 6, f"Дата: {datetime.now():%d.%m.%Y %H:%M}", new_x="LMARGIN", new_y="NEXT")
    pdf.set_text_color(0, 0, 0)
    pdf.ln(2)
    head = FontFace(emphasis="BOLD", color=(255, 255, 255), fill_color=(200, 55, 30))
    for b in blocks:
        if b[0] == "h":
            if pdf.will_page_break(20):
                pdf.add_page()
            pdf.set_font("DejaVu", "B", 12)
            pdf.multi_cell(0, 7, _clean(b[1]), new_x="LMARGIN", new_y="NEXT")
        elif b[0] in ("p", "small"):
            pdf.set_font("DejaVu", size=9.5 if b[0] == "p" else 8.5)
            if b[0] == "small":
                pdf.set_text_color(107, 101, 93)
            pdf.multi_cell(0, 5, _clean(b[1]), new_x="LMARGIN", new_y="NEXT")
            pdf.set_text_color(0, 0, 0)
            pdf.ln(2)
        elif b[0] == "table":
            _, headings, widths, rows = b
            pdf.set_font("DejaVu", size=8.5)
            with pdf.table(col_widths=widths, headings_style=head, line_height=4.6, text_align="LEFT") as t:
                t.row([str(h) for h in headings])
                for row in rows:
                    t.row([_clean(v) if not isinstance(v, float) else f"{v:,.2f}".replace(",", " ") for v in row])
            pdf.ln(3)
    return bytes(pdf.output())


# ================================================================ Расчёт платежей

CALC_DISCLAIMER = ("Расчёт предварительный. Курс — официальный курс НБ РК на указанную дату; для ДТ применяется курс "
                   "на день регистрации декларации. Ставки с пометкой «не подтверждена» проверьте по ЕТТ ЕАЭС. "
                   "Таможенная стоимость должна включать расходы по ст. 40 ТК ЕАЭС (перевозка до границы, страхование и т.п.).")


def _calc_rows(res: dict) -> list[list]:
    return [[n, r["name"], format_code(r["tnved_code"]), float(r["value"]), r["currency"], round(r["rate"], 4),
             r["tv_kzt"], r["duty_source"] + ("" if r["duty_confirmed"] else " (не подтверждена)"), r["duty_kzt"],
             r["excise_kzt"], f"{r['vat_pct']:g}%", r["vat_kzt"], r["total_kzt"], r["notes"] or "—"]
            for n, r in enumerate(res["rows"], 1)]


CALC_COLS = [("№", 5), ("Товар", 26), ("Код ТН ВЭД", 15), ("Стоимость", 13), ("Валюта", 8), ("Курс НБ РК", 11),
             ("Тамож. стоимость, ₸", 16), ("Ставка пошлины", 24), ("Пошлина, ₸", 14), ("Акциз, ₸", 12),
             ("НДС", 7), ("НДС, ₸", 14), ("Итого по товару, ₸", 16), ("Примечания", 40)]


def calc_xlsx(res: dict, title: str) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "Расчёт"
    _xl_title(ws, title, f"Курс НБ РК на {res['rate_date']:%d.%m.%Y}")
    rows = _calc_rows(res)
    _xl_table(ws, 4, CALC_COLS, rows)
    t = res["totals"]
    r = 5 + len(rows) + 1
    for label, v in [("Таможенная стоимость, ₸", t["tv"]), ("Пошлина, ₸", t["duty"]), ("Акциз, ₸", t["excise"]),
                     ("НДС, ₸", t["vat"]), ("Таможенный сбор, ₸", t["fee"]), ("ВСЕГО К УПЛАТЕ, ₸", t["all"])]:
        ws.cell(r, 12, label).font = Font(bold=True)
        c = ws.cell(r, 13, v)
        c.number_format = "#,##0.00"
        c.font = Font(bold=True)
        r += 1
    _xl_text_sheet(wb, "Пояснения", [
        ("Курсы", "; ".join(f"1 {c} = {x['per_unit']:.4f} ₸" for c, x in res["rates"].items())),
        ("Таможенный сбор", f"{res['fee_basis']}" + ("" if res["fee_confirmed"] else " (не подтверждён — проверить)")),
        ("Допущения", res["assumptions"]),
        ("Важно", CALC_DISCLAIMER),
    ])
    return _xl_bytes(wb)


def calc_pdf(res: dict, title: str) -> bytes:
    t = res["totals"]
    rows = [[str(r[0]), r[1], r[2], f"{r[3]:,.2f} {r[4]}".replace(",", " "), r[6], r[7], r[8], r[11], r[12]]
            for r in _calc_rows(res)]
    totals = [["Таможенная стоимость", t["tv"]], ["Пошлина", t["duty"]], ["Акциз", t["excise"]],
              ["НДС", t["vat"]], ["Таможенный сбор", t["fee"]], ["ВСЕГО К УПЛАТЕ", t["all"]]]
    blocks = [
        ("p", f"Курс НБ РК на {res['rate_date']:%d.%m.%Y}: " +
         "; ".join(f"1 {c} = {x['per_unit']:.4f} ₸" for c, x in res["rates"].items())),
        ("table", ["№", "Товар", "Код", "Стоимость", "Тамож. ст-ть, ₸", "Ставка пошлины", "Пошлина, ₸", "НДС, ₸", "Итого, ₸"],
         (8, 50, 26, 30, 30, 50, 26, 26, 27), rows),
        ("h", "Итого"),
        ("table", ["Платёж", "Сумма, ₸"], (80, 50), totals),
        ("h", "Пояснения"),
        ("p", "Таможенный сбор: " + (res["fee_basis"] or "—")),
        ("p", "Допущения: " + (res["assumptions"] or "—")),
    ]
    blocks += [("p", f"{n}. {r['name']}: {r['notes']}") for n, r in enumerate(res["rows"], 1) if r.get("notes")]
    blocks.append(("small", CALC_DISCLAIMER))
    return _pdf_doc(title, blocks, landscape=True)


# ================================================================ Проверка ДТ

DTCHECK_FILLS = {"ошибка": FILL["не совпадает"], "предупреждение": FILL["спорно"], "в порядке": FILL["совпадает"]}
ORDER = {"ошибка": 0, "предупреждение": 1, "нет данных": 2, "в порядке": 3}


def dtcheck_xlsx(res: dict, title: str) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "Проверка ДТ"
    _xl_title(ws, title)
    rows = [[r["graph"], r["graph_name"], r["dt_value"], r["docs_value"], r["status"], r["comment"]]
            for r in sorted(res["rows"], key=lambda r: ORDER.get(r["status"], 9))]
    _xl_table(ws, 4, [("Графа", 10), ("Название", 24), ("В ДТ", 40), ("По документам", 40), ("Результат", 15),
                      ("Комментарий / как исправить", 60)], rows, DTCHECK_FILLS, 5)
    _xl_text_sheet(wb, "Итог", [("Итог проверки", res["summary"]),
                                ("Важно", "Проверка автоматическая и не заменяет контроль декларанта.")])
    return _xl_bytes(wb)


def dtcheck_pdf(res: dict, title: str) -> bytes:
    rows = [[r["graph"], r["graph_name"], r["dt_value"], r["docs_value"], r["status"], r["comment"]]
            for r in sorted(res["rows"], key=lambda r: ORDER.get(r["status"], 9))]
    return _pdf_doc(title, [
        ("h", "Итог"), ("p", res["summary"]),
        ("h", "Проверка по графам"),
        ("table", ["Графа", "Название", "В ДТ", "По документам", "Результат", "Комментарий"],
         (16, 34, 55, 55, 24, 89), rows),
        ("small", "Проверка автоматическая и не заменяет контроль декларанта."),
    ], landscape=True)


# ================================================================ Данные для ДТ (Сектор+)

def _num_or_text(v):
    s = re.sub(r"[\s ]", "", str(v or "")).replace(",", ".")
    try:
        return float(s) if s else ""
    except ValueError:
        return v


DTFILL_ITEM_COLS = [("№ (гр. 32)", 8), ("Гр. 31 Описание", 70), ("Гр. 33 Код ТН ВЭД", 14), ("Гр. 34 Страна происх.", 10),
                    ("Гр. 35 Брутто, кг", 11), ("Гр. 38 Нетто, кг", 11), ("Гр. 41 Кол-во", 10), ("Гр. 41 Ед.", 8),
                    ("Гр. 42 Цена", 13), ("Валюта", 8), ("≈ Стоимость по инвойсу, ₸ (ориентир для гр. 45)", 18),
                    ("Гр. 44 Документы", 45), ("Примечания", 40)]


def _dtfill_item_rows(res: dict) -> list[list]:
    return [[n, it["g31"], re.sub(r"\D", "", it["g33"]) or it["g33"], it["g34"], _num_or_text(it["g35"]),
             _num_or_text(it["g38"]), _num_or_text(it["g41_qty"]), it["g41_unit"], _num_or_text(it["g42"]),
             it["g42_currency"], it.get("g45_hint") if it.get("g45_hint") is not None else "—", it["g44"],
             it["notes"] or "—"]
            for n, it in enumerate(res["items"], 1)]


def dtfill_xlsx(res: dict, title: str) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "Общие графы"
    _xl_title(ws, title)
    _xl_table(ws, 4, [("Графа", 8), ("Название", 30), ("Значение", 70), ("Источник", 40)],
              [[h["graph"], h["name"], h["value"], h["source"]] for h in res["header"]])
    t = wb.create_sheet("Товары")
    _xl_table(t, 1, DTFILL_ITEM_COLS, _dtfill_item_rows(res))
    _xl_text_sheet(wb, "Примечания", [
        ("Что уточнить", res.get("notes")),
        ("Как перенести в Сектор+",
         "Значения можно копировать по графам. Если в вашей версии Сектор+ есть загрузка товаров из Excel, "
         "пришлите боту пример файла-шаблона загрузки — бот подготовит таблицу точно под него."),
        ("Важно", "Графа 45 — ориентир по цене инвойса без дополнительных начислений (ст. 40 ТК ЕАЭС). "
                  "Курс в графе 23 — на дату подготовки; при подаче нужен курс на день регистрации ДТ. "
                  "Ответственность за сведения в ДТ несёт декларант."),
    ])
    return _xl_bytes(wb)


def dtfill_pdf(res: dict, title: str) -> bytes:
    rows = [[str(r[0]), r[1], r[2], r[3], str(r[4]), str(r[5]), f"{r[6]} {r[7]}", f"{r[8]} {r[9]}", r[11]]
            for r in _dtfill_item_rows(res)]
    return _pdf_doc(title, [
        ("h", "Общие графы"),
        ("table", ["Графа", "Название", "Значение", "Источник"], (16, 50, 140, 67),
         [[h["graph"], h["name"], h["value"], h["source"]] for h in res["header"]]),
        ("h", "Товары"),
        ("table", ["№", "Гр. 31", "Гр. 33", "Гр. 34", "Гр. 35", "Гр. 38", "Гр. 41", "Гр. 42", "Гр. 44"],
         (8, 95, 22, 13, 17, 17, 20, 24, 57), rows),
        ("h", "Что уточнить"), ("p", res.get("notes") or "—"),
        ("small", "Ответственность за сведения в ДТ несёт декларант."),
    ], landscape=True)
