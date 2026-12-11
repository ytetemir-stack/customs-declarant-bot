"""Чтение входящих файлов и превращение их в content-блоки для Claude."""

import base64
import csv
import io

from docx import Document

IMAGE_TYPES = ("image/jpeg", "image/png", "image/webp", "image/gif")
MAX_IMAGE_SIDE = 1600  # длинная сторона фото, px: меньше токенов, текст документов читается так же
MAX_TEXT_CHARS = 300_000  # текста из одного файла (Excel, Word, TXT): больше — обрезаем, чтобы запрос не стоил как книга

# защита от «бомб»-картинок: фото больше ~100 Мпикс Pillow не откроет (обычный скан — 10–30 Мпикс)
try:
    from PIL import Image as _Image
    _Image.MAX_IMAGE_PIXELS = 50_000_000
except ImportError:  # pragma: no cover
    pass


def _cut(text: str) -> str:
    if len(text) <= MAX_TEXT_CHARS:
        return text
    return text[:MAX_TEXT_CHARS] + f"\n\n[… файл обрезан: прочитаны первые {MAX_TEXT_CHARS:,} символов]".replace(",", " ")


def shrink_image(data: bytes) -> bytes | None:
    """Уменьшает большое фото до MAX_IMAGE_SIDE (JPEG). None — если уменьшать не нужно или не получилось."""
    try:
        from PIL import Image
        img = Image.open(io.BytesIO(data))
        if max(img.size) <= MAX_IMAGE_SIDE:
            return None
        img = img.convert("RGB")
        img.thumbnail((MAX_IMAGE_SIDE, MAX_IMAGE_SIDE))
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=88)
        return buf.getvalue()
    except Exception:  # noqa: BLE001 — не картинка или битый файл: отправим как есть
        return None


def excel_to_text(data: bytes, name: str) -> str:
    n = name.lower()
    if n.endswith(".csv"):
        text = data.decode("utf-8-sig", errors="replace")
        return "\n".join(",".join(r) for r in csv.reader(io.StringIO(text)))
    if n.endswith(".xls"):
        import xlrd
        wb = xlrd.open_workbook(file_contents=data)
        parts = []
        for sh in wb.sheets():
            rows = [",".join(str(sh.cell_value(r, c)) for c in range(sh.ncols)) for r in range(sh.nrows)]
            parts.append(f"--- Лист «{sh.name}» ---\n" + "\n".join(rows))
        return "\n\n".join(parts)
    from openpyxl import load_workbook
    wb = load_workbook(io.BytesIO(data), data_only=True, read_only=True)
    parts = []
    for ws in wb.worksheets:
        rows = []
        for row in ws.iter_rows(values_only=True):
            if any(v is not None for v in row):
                rows.append(",".join("" if v is None else str(v) for v in row))
        parts.append(f"--- Лист «{ws.title}» ---\n" + "\n".join(rows))
    return "\n\n".join(parts)


def docx_to_text(data: bytes) -> str:
    doc = Document(io.BytesIO(data))
    out = [p.text for p in doc.paragraphs if p.text.strip()]
    for t in doc.tables:
        for row in t.rows:
            out.append(" | ".join(c.text.strip() for c in row.cells))
    return "\n".join(out)


MAX_EMBEDDED_IMAGES = 20  # картинок из одного Excel/Word, не больше


def office_images(data: bytes) -> list[dict]:
    """Фото, вставленные в Excel (.xlsx) или Word (.docx): товары в спецификации, этикетки, шильдики.
    Возвращает image-блоки. Мелкие значки и логотипы (меньше 120 px) пропускаем."""
    import zipfile

    from PIL import Image
    out = []
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        return out
    names = sorted(n for n in z.namelist() if n.startswith(("xl/media/", "word/media/")))
    for n in names:
        if len(out) >= MAX_EMBEDDED_IMAGES:
            break
        try:
            raw = z.read(n)
            img = Image.open(io.BytesIO(raw))
            if min(img.size) < 120:
                continue
            img = img.convert("RGB")
            img.thumbnail((MAX_IMAGE_SIDE, MAX_IMAGE_SIDE))
            buf = io.BytesIO()
            img.save(buf, "JPEG", quality=88)
        except Exception:  # noqa: BLE001 — EMF/WMF и битые картинки пропускаем
            continue
        out.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                                "data": base64.standard_b64encode(buf.getvalue()).decode()}})
    return out


def _with_images(text_block: dict, data: bytes, name: str) -> list[dict]:
    imgs = office_images(data)
    if not imgs:
        return [text_block]
    return [text_block, {"type": "text", "text": f"Фото и картинки из файла «{name}» (по порядку, {len(imgs)} шт.) — "
                                                 "учитывай их: на них может быть товар, этикетка, маркировка, текст:"}] + imgs


def file_to_blocks(data: bytes, name: str, mime: str) -> list[dict]:
    n = name.lower()
    def b64() -> str:
        return base64.standard_b64encode(data).decode()

    if mime.startswith("image/") or n.endswith((".jpg", ".jpeg", ".png", ".webp", ".gif")):
        media = mime if mime in IMAGE_TYPES else "image/jpeg"
        small = shrink_image(data)
        if small:
            data, media = small, "image/jpeg"
        return [{"type": "image", "source": {"type": "base64", "media_type": media, "data": b64()}}]
    if n.endswith(".pdf") or mime == "application/pdf":
        return [{"type": "document", "source": {"type": "base64", "media_type": "application/pdf", "data": b64()}}]
    if n.endswith((".xlsx", ".xlsm", ".xls", ".csv")):
        block = {"type": "text", "text": f"Файл «{name}» (таблица):\n{_cut(excel_to_text(data, name))}"}
        return _with_images(block, data, name) if n.endswith((".xlsx", ".xlsm")) else [block]
    if n.endswith(".docx"):
        return _with_images({"type": "text", "text": f"Файл «{name}» (Word):\n{_cut(docx_to_text(data))}"}, data, name)
    if n.endswith(".txt") or mime.startswith("text/"):
        return [{"type": "text", "text": f"Файл «{name}»:\n{_cut(data.decode('utf-8', errors='replace'))}"}]
    raise ValueError("Этот формат не поддерживается. Пришлите фото, PDF, Excel, Word или TXT.")
