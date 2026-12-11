"""Пакет сопроводительных документов: распаковка, подготовка для Claude и разрезание на отдельные документы."""

import base64
import io
import os
import re
import zipfile

from PIL import Image
from pypdf import PdfReader, PdfWriter

from files_in import IMAGE_TYPES, file_to_blocks

MAX_REQUEST_MB = 28  # запас до лимита Claude API на размер запроса (32 МБ)
# защита от ZIP-бомб: архив, который распаковывается в гигабайты, не открываем
ZIP_MAX_FILES = 100
ZIP_MAX_TOTAL_MB = 150
ZIP_MAX_RATIO = 100  # во сколько раз файл может быть больше сжатого (обычные документы — до 10–20)
IMG_EXT = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".tif", ".tiff")
OFFICE_EXT = (".docx", ".xlsx", ".xlsm", ".xls", ".csv", ".txt")


def _zip_name(info: zipfile.ZipInfo) -> str:
    # архивы из Windows часто хранят русские имена в cp866
    if info.flag_bits & 0x800:
        return info.filename
    try:
        return info.filename.encode("cp437").decode("cp866")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return info.filename


def expand(files: list[dict]) -> list[dict]:
    """Распаковывает ZIP-архивы. На входе и выходе: [{'name', 'mime', 'data'}]."""
    out = []
    for f in files:
        if f["name"].lower().endswith(".zip"):
            with zipfile.ZipFile(io.BytesIO(f["data"])) as z:
                infos = [i for i in z.infolist() if not i.is_dir()]
                if len(infos) > ZIP_MAX_FILES:
                    raise ValueError(f"В архиве больше {ZIP_MAX_FILES} файлов — разделите его на части.")
                if sum(i.file_size for i in infos) > ZIP_MAX_TOTAL_MB * 1024 * 1024:
                    raise ValueError(f"Архив распаковывается больше чем в {ZIP_MAX_TOTAL_MB} МБ — разделите его на части.")
                for info in infos:
                    path = _zip_name(info)
                    name = os.path.basename(path)
                    if not name or name.startswith(".") or "__MACOSX" in path:
                        continue
                    if info.file_size > max(info.compress_size, 1) * ZIP_MAX_RATIO and info.file_size > 10 * 1024 * 1024:
                        raise ValueError(f"Файл «{name}» в архиве подозрительно сильно сжат — архив не открываю.")
                    data = z.read(info)
                    if len(data) > info.file_size:  # заголовок архива соврал о размере
                        raise ValueError("Архив повреждён.")
                    out.append({"name": name, "mime": "", "data": data})
        else:
            out.append(f)
    return out


def _kind(f: dict) -> str:
    n = f["name"].lower()
    if n.endswith(".pdf") or f["mime"] == "application/pdf":
        return "pdf"
    if n.endswith(IMG_EXT) or f["mime"].startswith("image/"):
        return "image"
    if n.endswith(OFFICE_EXT):
        return "office"
    return "other"


def _to_jpeg(data: bytes) -> bytes:
    img = Image.open(io.BytesIO(data))
    img = img.convert("RGB")
    img.thumbnail((2400, 2400))
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=88)
    return buf.getvalue()


def prepare(files: list[dict]) -> tuple[list[dict], list[dict]]:
    """Готовит файлы пакета: возвращает (units, content-блоки для Claude)."""
    units, blocks, total = [], [], 0
    for i, f in enumerate(expand(files), 1):
        kind = _kind(f)
        u = {"idx": i, "name": f["name"], "kind": kind, "data": f["data"], "pages": 1}
        head = f"=== Файл №{i}: «{f['name']}»"
        try:
            if kind == "pdf":
                u["pages"] = len(PdfReader(io.BytesIO(f["data"])).pages)
                blocks.append({"type": "text", "text": f"{head} (PDF, страниц: {u['pages']}) ==="})
                blocks.append({"type": "document", "source": {"type": "base64", "media_type": "application/pdf",
                                                             "data": base64.standard_b64encode(f["data"]).decode()}})
                total += len(f["data"])
            elif kind == "image":
                if f["mime"] not in IMAGE_TYPES or len(f["data"]) > 4_000_000:
                    u["data"] = _to_jpeg(f["data"])
                    f = {**f, "mime": "image/jpeg", "data": u["data"]}
                blocks.append({"type": "text", "text": f"{head} (изображение, 1 страница) ==="})
                blocks += file_to_blocks(f["data"], "x.jpg" if f["mime"] == "image/jpeg" else f["name"], f["mime"])
                total += len(f["data"])
            elif kind == "office":
                blocks.append({"type": "text", "text": f"{head} (файл Office — не разрезается, считать 1 страницей) ==="})
                blocks += file_to_blocks(f["data"], f["name"], f["mime"])
            else:
                blocks.append({"type": "text", "text": f"{head} — формат не читается, содержимое недоступно ==="})
        except Exception as e:  # noqa: BLE001 — битый файл не должен ронять весь пакет
            u["kind"] = "other"
            blocks.append({"type": "text", "text": f"{head} — не удалось прочитать ({e}) ==="})
        units.append(u)
    if total * 4 / 3 > MAX_REQUEST_MB * 1024 * 1024:
        raise ValueError("Пакет слишком большой для одного запроса. Разделите его на 2–3 части.")
    if not units:
        raise ValueError("В присланных файлах нет документов.")
    return units, blocks


def _safe(name: str) -> str:
    name = re.sub(r'[\\/:*?"<>|\n\r\t]+', " ", name).strip()
    return re.sub(r"\s{2,}", " ", name)[:90] or "документ"


def split(units: list[dict], documents: list[dict]) -> list[tuple[str, bytes]]:
    """Собирает файлы по найденным документам. Возвращает [(имя файла, байты)]."""
    by_idx = {u["idx"]: u for u in units}
    used: dict[int, set] = {u["idx"]: set() for u in units}
    out = []

    def add_pdf_pages(writer: PdfWriter, u: dict, p_from: int, p_to: int) -> None:
        if u["kind"] == "pdf":
            reader = PdfReader(io.BytesIO(u["data"]))
            n = len(reader.pages)
            a, b = max(1, p_from), min(n, max(p_from, p_to))
            for p in range(a, b + 1):
                writer.add_page(reader.pages[p - 1])
                used[u["idx"]].add(p)
        elif u["kind"] == "image":
            img = Image.open(io.BytesIO(u["data"])).convert("RGB")
            buf = io.BytesIO()
            img.save(buf, "PDF", resolution=150)
            writer.add_page(PdfReader(io.BytesIO(buf.getvalue())).pages[0])
            used[u["idx"]].add(1)

    for n, d in enumerate(documents, 1):
        parts = [p for p in d.get("parts", []) if p.get("file") in by_idx]
        if not parts:
            continue
        base = f"{n:02d} {_safe(d.get('title') or d.get('doc_type') or 'документ')}"
        office = [by_idx[p["file"]] for p in parts if by_idx[p["file"]]["kind"] in ("office", "other")]
        visual = [p for p in parts if by_idx[p["file"]]["kind"] in ("pdf", "image")]
        for u in office:  # Word/Excel пересылаем как есть, под новым именем
            ext = os.path.splitext(u["name"])[1]
            out.append((f"{base}{ext}", u["data"]))
            used[u["idx"]].add(1)
        if visual:
            w = PdfWriter()
            for p in visual:
                add_pdf_pages(w, by_idx[p["file"]], int(p.get("page_from") or 1), int(p.get("page_to") or 1))
            if len(w.pages):
                buf = io.BytesIO()
                w.write(buf)
                out.append((f"{base}.pdf", buf.getvalue()))

    # страницы, которые никуда не попали, — отдельным файлом, чтобы ничего не потерять
    w = PdfWriter()
    for u in units:
        if u["kind"] == "pdf":
            n = len(PdfReader(io.BytesIO(u["data"])).pages)
            for p in range(1, n + 1):
                if p not in used[u["idx"]]:
                    add_pdf_pages(w, u, p, p)
        elif u["kind"] == "image" and not used[u["idx"]]:
            add_pdf_pages(w, u, 1, 1)
        elif u["kind"] in ("office", "other") and not used[u["idx"]]:
            out.append((f"99 Не распознано — {_safe(u['name'])}", u["data"]))
    if len(w.pages):
        buf = io.BytesIO()
        w.write(buf)
        out.append(("99 Не распознанные страницы.pdf", buf.getvalue()))
    return out
