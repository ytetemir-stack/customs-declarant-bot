"""Перевод в PDF: каждый документ на своей странице, бланк, заголовок, таблицы — как в оригинале."""
import html
import re
from html.parser import HTMLParser

ALLOWED = {
    "section", "div", "p", "h1", "h2", "h3", "b", "strong", "i", "em", "u", "br", "span",
    "table", "thead", "tbody", "tr", "th", "td", "ol", "ul", "li", "sup", "sub",
}
VOID = {"br"}
DROP = {"script", "style", "head", "title", "iframe", "object", "svg", "math", "template", "noscript"}
ATTRS = {"class", "colspan", "rowspan"}

CSS = """
@page {
  size: A4; margin: 16mm 14mm 18mm 14mm;
  @bottom-center { content: "Перевод с " string(src) " — стр. " counter(page);
                   font-family: "DejaVu Sans", sans-serif; font-size: 7.5pt; color: #777; }
}
html { string-set: src attr(data-src); }
body { font-family: "DejaVu Sans", "Noto Sans CJK SC", sans-serif; font-size: 9.5pt;
       line-height: 1.3; color: #000; }
section.doc { break-before: page; }
section.doc:first-of-type { break-before: auto; }
.lead { font-style: italic; color: #444; font-size: 8.5pt; margin-bottom: 8pt; }
.letterhead { font-style: italic; color: #444; font-size: 8.5pt; margin-bottom: 6pt; }
h1 { text-align: center; font-size: 16pt; font-weight: bold; margin: 6pt 0 6pt; }
h2 { color: #1f3864; font-size: 11pt; margin: 10pt 0 3pt; break-after: avoid; }
h3 { font-size: 10pt; margin: 8pt 0 3pt; break-after: avoid; }
.sub { text-align: center; font-style: italic; color: #555; font-size: 8.5pt; margin-bottom: 6pt; }
p { margin: 2pt 0 4pt; }
p.f { margin: 0 0 1pt; }
p.stamp { font-style: italic; color: #444; margin-top: 4pt; }
p.note { font-style: italic; color: #444; margin-top: 6pt; }
table { width: 100%; border-collapse: collapse; margin: 6pt 0; font-size: 8pt; }
th, td { border: 0.6pt solid #000; padding: 2.5pt 3pt; vertical-align: middle; text-align: left; }
th { background: #e8eef6; font-weight: bold; text-align: center; }
td.num { white-space: nowrap; }
tr.total td, tr.total th { font-weight: bold; }
tr { break-inside: avoid; }
table.form td { vertical-align: top; }
table.kv td:first-child { width: 32%; }
ol, ul { margin: 2pt 0 4pt 16pt; padding: 0; }
"""


class _Clean(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out = []
        self.skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in DROP:
            self.skip += 1
            return
        if tag not in ALLOWED:
            return
        keep = "".join(f' {k}="{html.escape(v or "", quote=True)}"' for k, v in attrs
                       if k in ATTRS and re.fullmatch(r"[\w \-]{0,40}", v or ""))
        self.out.append(f"<{tag}{keep}>")

    def handle_endtag(self, tag):
        if tag in DROP:
            self.skip = max(0, self.skip - 1)
            return
        if tag in ALLOWED and tag not in VOID:
            self.out.append(f"</{tag}>")

    def handle_data(self, data):
        if not self.skip:
            self.out.append(html.escape(data, quote=False))


def clean_html(fragment: str) -> str:
    c = _Clean()
    c.feed(fragment)
    c.close()
    return "".join(c.out)


def _no_fetch(url, *a, **k):
    raise ValueError("внешние ресурсы отключены")


def build_html(fragment: str, source: str, lead: str = "") -> str:
    body = clean_html(fragment)
    if "<section" not in body:
        if "<" not in fragment:  # пришёл простой текст — сохраняем переносы
            body = "<p>" + body.replace("\n\n", "</p><p>").replace("\n", "<br>") + "</p>"
        body = f'<section class="doc">{body}</section>'
    if lead:
        body = f'<div class="lead">{html.escape(lead)}</div>' + body
    src = html.escape(source or "иностранного языка", quote=True)
    return (f'<!DOCTYPE html><html lang="ru" data-src="{src}"><head><meta charset="utf-8">'
            f"<style>{CSS}</style></head><body>{body}</body></html>")


def translation_pdf(fragment: str, source: str, lead: str = "") -> bytes:
    from weasyprint import HTML  # импорт здесь: библиотека тяжёлая

    return HTML(string=build_html(fragment, source, lead), url_fetcher=_no_fetch).write_pdf()
