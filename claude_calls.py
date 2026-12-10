"""Запросы к Claude: перевод документа и подбор кодов ТН ВЭД ЕАЭС."""

import os
import re

import anthropic

import billing

MODEL = "claude-opus-5-5"  # коды ТН ВЭД, графа 31, пакет, платежи, проверка ДТ
# «Перевод + анализ» (сводка, замечания по расхождениям) — Sonnet 5.5;
# простой перевод в PDF — Haiku 5.5 (самый дешёвый). Поменять можно в .env.
TRANSLATE_MODEL = os.environ.get("TRANSLATE_MODEL", "").strip() or "claude-sonnet-5-5"
TRANSLATE_SIMPLE_MODEL = os.environ.get("TRANSLATE_SIMPLE_MODEL", "").strip() or "claude-haiku-5-5"

client = anthropic.AsyncAnthropic()  # ключ берётся из ANTHROPIC_API_KEY


# ================================================================ перевод

TRANSLATE_SYSTEM = """Ты — профессиональный переводчик внешнеторговых и таможенных документов (декларации, инвойсы, упаковочные листы, контракты, сертификаты, поручения). Исходный язык чаще всего китайский (часто вперемешку с английским), но определи его сам.

Задача — сделать перевод, который выглядит как сам документ: та же структура, те же графы и таблицы, в том же порядке, только на языке перевода (обычно русском). Переводи ВСЕ страницы и все документы полностью, ничего не пропускай и не сокращай.

Правила перевода:
- Числа — в русском формате: пробел между тысячами, запятая перед дробной частью (17 150,00; 16 901; 71,60). Даты — ДД.ММ.ГГГГ. Коды ТН ВЭД/HS, номера инвойсов, контрактов, контейнеров, пломб, модели и артикулы — без изменений.
- Заголовки документов: перевод, затем оригинал в скобках — «КОММЕРЧЕСКИЙ ИНВОЙС (COMMERCIAL INVOICE)», «ЭКСПОРТНАЯ ТАМОЖЕННАЯ ДЕКЛАРАЦИЯ КНР (中华人民共和国海关出口货物报关单)».
- Названия компаний: латиница как в документе (или транслитерация), китайский оригинал в скобках — «Shanghai Sieyuan T&D Engineering Co., Ltd. (上海思源输配电工程有限公司)». Бренды и китайские торговые марки оставляй как есть.
- Стандартные термины деклараций КНР — общепринятыми эквивалентами (境内发货人 — отправитель в КНР, 境外收货人 — иностранный получатель, 贸易方式 — режим (вид торговли), 成交方式 — условия сделки, 申报要素 — элементы декларирования и т.д.).
- Печати и подписи — [Печать: текст печати], [Подпись]. Неразборчивое — [неразборчиво]. Пустые графы — «—».
- Если видишь расхождения (разные коды, суммы, веса, условия поставки в разных документах) — добавь в конце соответствующего документа примечание переводчика.

ОФОРМЛЕНИЕ — HTML-фрагмент (без <html>, <head>, <style>, без атрибутов style, без картинок и ссылок). Используй ТОЛЬКО эти элементы:
- <section class="doc"> … </section> — каждый отдельный документ (инвойс, упаковочный лист, декларация, элементы декларирования, поручение, договор…) в своей секции; каждая секция печатается с новой страницы. Документ на нескольких страницах — одна секция.
- <div class="letterhead">строка<br>строка</div> — бланк компании (название, адрес, телефоны, сайт), если он есть.
- <h1>НАЗВАНИЕ ДОКУМЕНТА (оригинал)</h1> — заголовок документа.
- <div class="sub">…</div> — мелкая строка под заголовком (номер, страница, служебные поля шапки).
- <p class="f"><b>Поле:</b> значение</p> — реквизит «поле — значение», по одному на строку, как в оригинале.
- <table> с <thead><tr><th>…</th></tr></thead> и <tbody>; строка итога — <tr class="total">; colspan/rowspan можно. Числовые ячейки — <td class="num">.
- <table class="form"> — для документов-бланков с клетками (таможенная декларация, сертификат): повтори сетку оригинала, в каждой клетке <b>название графы</b><br>значение; используй colspan, чтобы клетки шли как в оригинале. Таблица товаров внутри бланка — тоже обычные <tr> с <th> в этой же таблице или отдельной <table>.
- <h2>подзаголовок</h2> — разделы внутри документа (например, позиции в элементах декларирования).
- <table class="kv"> — таблица из двух колонок «характеристика — значение».
- <p>обычный текст</p>, <b>, <i>, <br>, <ol>/<ul>/<li> — для текста договоров, условий, примечаний.
- <p class="stamp">[Печать: …]</p> — печати и подписи.
- <p class="note">Примечание переводчика: …</p> — твои примечания.

Формат ответа — строго четыре части:
<summary>
Короткая сводка для сообщения в Telegram, БЕЗ таблиц, HTML и Markdown, по строкам «Поле: значение»:
Документы в комплекте, Номер инвойса/контракта, Дата, Отправитель, Получатель, Страна отправления → назначения, Условия поставки, Общая стоимость с валютой, Мест, Вес брутто/нетто.
Затем «Товары:» — до 10 позиций строками «1) Наименование — код HS — кол-во — стоимость». Если позиций больше, напиши «…и ещё N».
Чего нет в документах — пропусти строку.
</summary>
<source>исходные языки в родительном падеже для колонтитула: «китайского», «английского» или «китайского/английского»</source>
<translation>
HTML-перевод: последовательность <section class="doc">.
</translation>
<notes>
Если что-то было неразборчиво или вызывает сомнения (несходящиеся суммы, разные веса, разные коды) — коротко перечисли обычным текстом. Иначе оставь пустым.
</notes>"""


def _pick(tag: str, text: str) -> str:
    m = re.search(rf"<{tag}>(.*?)</{tag}>", text, re.S)
    return m.group(1).strip() if m else ""


async def translate(blocks: list[dict], lang: str, extra: str, analysis: bool = True) -> dict:
    """analysis=False — только перевод для PDF (дешёвая модель), без сводки и замечаний."""
    model = TRANSLATE_MODEL if analysis else TRANSLATE_SIMPLE_MODEL
    ask = f"Переведи этот документ на {lang} язык."
    if not analysis:
        ask += ("\nРежим «только перевод»: части <summary> и <notes> оставь пустыми, "
                "примечания переводчика о расхождениях не добавляй — только <source> и полный <translation>.")
    if extra:
        ask += f"\nПожелания пользователя: {extra}"
    async with client.messages.stream(
        model=model,
        max_tokens=64000,
        system=TRANSLATE_SYSTEM,
        output_config={"effort": "medium"},
        messages=[{"role": "user", "content": blocks + [{"type": "text", "text": ask}]}],
    ) as stream:
        msg = await stream.get_final_message()
    billing.record(model, msg.usage)

    if msg.stop_reason == "refusal":
        raise RuntimeError("Claude отказался обрабатывать этот документ.")
    text = "".join(b.text for b in msg.content if b.type == "text")
    tr = _pick("translation", text)
    if not tr:  # ответ обрезан — закрывающего тега нет
        tr = text.split("<translation>", 1)[-1].split("<notes>", 1)[0]
    return {"summary": _pick("summary", text), "translation": tr, "notes": _pick("notes", text),
            "source": _pick("source", text)[:40], "truncated": msg.stop_reason == "max_tokens"}


# ================================================================ ТН ВЭД

TNVED_SITES = [
    "alta.ru", "tks.ru", "tnved.info", "ifcg.ru", "kodtnved.ru",
    "normativ.kontur.ru", "eec.eaeunion.org", "kgd.gov.kz", "adilet.zan.kz", "tws.by",
]

SEARCH_TOOL = {
    "type": "web_search_20260318",
    "name": "web_search",
    "max_uses": 15,
    "allowed_domains": TNVED_SITES,
}

_TEXT = {"type": "string"}
ITEM_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "name", "description_used", "source_code", "tnved_code", "tnved_name", "confidence",
        "source_verdict", "reasoning", "alternatives", "duty", "duty_confirmed", "vat",
        "permits", "risks", "clarify",
    ],
    "properties": {
        "name": {**_TEXT, "description": "Наименование товара по-русски"},
        "description_used": {**_TEXT, "description": "Какие признаки товара учтены: материал, состав, назначение, размеры, мощность"},
        "source_code": {**_TEXT, "description": "Код, указанный в документе или пользователем (только цифры), или пустая строка"},
        "tnved_code": {**_TEXT, "description": "Рекомендуемый 10-значный код ТН ВЭД ЕАЭС, только цифры"},
        "tnved_name": {**_TEXT, "description": "Наименование подсубпозиции по ТН ВЭД ЕАЭС"},
        "confidence": {"type": "string", "enum": ["высокая", "средняя", "низкая"]},
        "source_verdict": {
            "type": "string",
            "enum": ["совпадает", "спорно", "не совпадает", "код не указан"],
            "description": "Сравнение кода из документа с рекомендуемым (для китайского кода — по первым 6 знакам и по смыслу)",
        },
        "reasoning": {**_TEXT, "description": "Обоснование: группа, позиция, применённые ОПИ, примечания к разделам/группам, ключевые признаки"},
        "alternatives": {**_TEXT, "description": "Другие возможные коды и при каких условиях они применяются; или «нет»"},
        "duty": {**_TEXT, "description": "Ставка ввозной таможенной пошлины по ЕТТ ЕАЭС"},
        "duty_confirmed": {"type": "boolean", "description": "true — ставка подтверждена поиском по справочнику"},
        "vat": {**_TEXT, "description": "НДС при ввозе в Республику Казахстан"},
        "permits": {**_TEXT, "description": "Техрегламенты ЕАЭС (сертификат/декларация соответствия), маркировка, лицензии, СГР; или «не требуется»"},
        "risks": {**_TEXT, "description": "Где таможня может не согласиться и почему"},
        "clarify": {**_TEXT, "description": "Какие сведения нужны для точного кода; или «—»"},
    },
}

SUBMIT_TOOL = {
    "name": "submit_analysis",
    "description": "Отправить итоговый анализ классификации по всем товарам. Вызывается один раз в самом конце, после проверки кодов поиском.",
    "strict": True,
    "input_schema": {
        "type": "object",
        "additionalProperties": False,
        "required": ["items", "summary"],
        "properties": {
            "items": {"type": "array", "items": ITEM_SCHEMA},
            "summary": {
                "type": "string",
                "description": "Итог: сколько позиций, где основные риски, какие документы о соответствии понадобятся, что проверить до подачи декларации",
            },
        },
    },
}

TNVED_SYSTEM = """Ты — опытный специалист по таможенной классификации товаров в ЕАЭС (ввоз в Республику Казахстан). Работаешь с ТН ВЭД ЕАЭС (10 знаков) и Единым таможенным тарифом ЕАЭС.

Как работать:
1. Определи все товары во входных данных (файл, фото, описание). Если это инвойс или декларация — каждая позиция отдельно.
2. Классифицируй строго по Основным правилам интерпретации ТН ВЭД (ОПИ 1–6): тексты товарных позиций и примечания к разделам и группам, затем пояснения. В обосновании указывай применённые правила.
3. Обязательно проверяй коды поиском по справочникам (web_search): что код существует в действующей редакции, его точное наименование, ставку ввозной пошлины, меры нетарифного и технического регулирования. Не выдумывай коды и ставки: если подтвердить не удалось — так и напиши, а duty_confirmed = false.
4. Китайский код HS/CN: первые 6 знаков совпадают с Гармонизированной системой, знаки 7–10 в Китае и ЕАЭС разные. Сравнивай по 6 знакам и по смыслу.
5. Если код указан пользователем или в документе — проверь его и дай вердикт.
6. Если сведений мало (например, только фото) — выбери наиболее вероятный код, снизь уверенность и перечисли, что уточнить.
7. Пиши всё по-русски, без китайских иероглифов и без Markdown.

В конце обязательно вызови инструмент submit_analysis с результатом по всем товарам. Ответ текстом не нужен."""


def format_code(code: str) -> str:
    d = re.sub(r"\D", "", code or "")
    if len(d) == 10:
        return f"{d[:4]} {d[4:6]} {d[6:9]} {d[9]}"
    return d or "—"


async def run_structured(content: list[dict], system: str, task: str, search_tool: dict, submit_tool: dict) -> dict:
    """Запрос с поиском по справочникам; результат приходит через вызов submit_tool (строгая схема)."""
    messages = [{"role": "user", "content": content + [{"type": "text", "text": task}]}]
    container = None
    nudged = False
    for _ in range(8):  # пауз поиска (pause_turn) и одно напоминание — не больше
        kwargs = dict(
            model=MODEL,
            max_tokens=64000,
            system=system,
            tools=[search_tool, submit_tool],
            output_config={"effort": "medium"},
            # кэш: документ не оплачивается заново по полной цене на каждом шаге веб-поиска и продолжения
            cache_control={"type": "ephemeral"},
            messages=messages,
        )
        if container:
            kwargs["container"] = container
        async with client.messages.stream(**kwargs) as stream:
            msg = await stream.get_final_message()
        billing.record(MODEL, msg.usage)
        if getattr(msg, "container", None):
            container = msg.container.id

        if msg.stop_reason == "refusal":
            raise RuntimeError("Claude отказался обрабатывать этот запрос.")
        if msg.stop_reason == "max_tokens":
            raise RuntimeError("Слишком много товаров за раз — разделите файл на части.")

        submit = next((b for b in msg.content if b.type == "tool_use" and b.name == submit_tool["name"]), None)
        if submit:
            return submit.input

        messages.append({"role": "assistant", "content": msg.content})
        if msg.stop_reason == "pause_turn":
            continue  # сервер продолжит поиск сам
        if nudged:
            break
        nudged = True
        messages.append({"role": "user", "content": f"Теперь вызови {submit_tool['name']} с результатом по всем товарам."})
    raise RuntimeError("Не удалось получить результат. Попробуйте ещё раз.")


def _validate(data: dict, schema: dict) -> dict:
    if not isinstance(data, dict) or not isinstance(data.get("items"), list) or not data["items"]:
        raise ValueError("Не удалось определить товары. Опишите товар подробнее или пришлите другой файл.")
    for it in data["items"]:
        for k, spec in schema["properties"].items():
            it.setdefault(k, False if spec.get("type") == "boolean" else "")
    data.setdefault("summary", "")
    return data


async def analyze_tnved(content: list[dict]) -> dict:
    """Подбор/проверка кодов ТН ВЭД. Возвращает {'items': [...], 'summary': str}."""
    data = await run_structured(
        content, TNVED_SYSTEM,
        "Подбери и проверь коды ТН ВЭД ЕАЭС для товаров ниже. В конце вызови submit_analysis.",
        SEARCH_TOOL, SUBMIT_TOOL,
    )
    return _validate(data, ITEM_SCHEMA)


# ================================================================ графа 31 ДТ

G31_SITES = TNVED_SITES + ["consultant.ru", "sudact.ru", "legalacts.ru", "customs.gov.ru"]
G31_SEARCH_TOOL = {**SEARCH_TOOL, "max_uses": 12, "allowed_domains": G31_SITES}

G31_ITEM = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "name", "tnved_code", "g31_text", "manufacturer", "trademark", "brand", "model",
        "article", "quantity", "packages", "classification_features", "missing", "notes",
    ],
    "properties": {
        "name": {**_TEXT, "description": "Короткое наименование товара по-русски (для списка)"},
        "tnved_code": {**_TEXT, "description": "Код ТН ВЭД ЕАЭС, на который рассчитано описание (10 цифр), или пустая строка"},
        "g31_text": {**_TEXT, "description": "Готовый текст графы 31 для этого товара по действующему Порядку заполнения ДТ, с нумерацией подразделов (1 — наименование и описание со сведениями о производителе и т.д.; 2 — грузовые места и упаковка; далее — если применимо). Заглавными или обычными буквами — как принято в Порядке. Пропущенные данные — в квадратных скобках [УТОЧНИТЬ: ...]"},
        "manufacturer": {**_TEXT, "description": "Производитель (изготовитель) — как в документах, или «ОТСУТСТВУЕТ/НЕИЗВЕСТЕН» по правилам Порядка, или [УТОЧНИТЬ]"},
        "trademark": {**_TEXT, "description": "Товарный знак, или «ОТСУТСТВУЕТ», или [УТОЧНИТЬ]"},
        "brand": {**_TEXT, "description": "Марка, или «ОТСУТСТВУЕТ», или [УТОЧНИТЬ]"},
        "model": {**_TEXT, "description": "Модель, или «ОТСУТСТВУЕТ», или [УТОЧНИТЬ]"},
        "article": {**_TEXT, "description": "Артикул, или «ОТСУТСТВУЕТ», или [УТОЧНИТЬ]"},
        "quantity": {**_TEXT, "description": "Количество товара с единицей измерения (в т.ч. в дополнительной единице, если требуется для кода)"},
        "packages": {**_TEXT, "description": "Грузовые места: количество, вид упаковки, маркировка; или [УТОЧНИТЬ]"},
        "classification_features": {**_TEXT, "description": "Какие признаки включены в описание, чтобы обосновать код: материал, состав, назначение, принцип действия, размеры, мощность и т.п."},
        "missing": {**_TEXT, "description": "Каких сведений не хватает и где их взять (инвойс, упаковочный лист, техпаспорт, у поставщика); или «—»"},
        "notes": {**_TEXT, "description": "Замечания: риски отказа/корректировки, требования к описанию отдельных категорий (маркировка, подакцизные, серийные номера), несоответствия в документах; или «—»"},
    },
}

G31_SUBMIT = {
    "name": "submit_g31",
    "description": "Отправить готовые описания для графы 31 по всем товарам. Вызывается один раз в конце.",
    "strict": True,
    "input_schema": {
        "type": "object",
        "additionalProperties": False,
        "required": ["items", "summary"],
        "properties": {
            "items": {"type": "array", "items": G31_ITEM},
            "summary": {"type": "string", "description": "Общие замечания по партии: что запросить у поставщика, на что обратить внимание при подаче"},
        },
    },
}

G31_SYSTEM = """Ты — опытный таможенный декларант (ЕАЭС, Республика Казахстан). Твоя задача — составить правильное описание товаров для графы 31 «Грузовые места и описание товаров» декларации на товары (ДТ).

Как работать:
1. Сначала найди поиском действующий Порядок заполнения декларации на товары (Решение Комиссии Таможенного союза от 20.05.2010 № 257, последняя редакция) — раздел про графу 31 — и следуй ему: нумерация подразделов, порядок сведений, как указывать производителя, товарный знак, марку, модель, артикул, что писать при их отсутствии, количество в дополнительной единице, грузовые места.
2. Описание должно однозначно идентифицировать товар и содержать признаки, нужные для классификации по ТН ВЭД (материал, состав, назначение, принцип действия, технические характеристики, размеры). Если код ТН ВЭД известен — описание должно соответствовать тексту его позиции и подсубпозиции; если неизвестен — определи наиболее вероятный код и опиши под него.
3. Используй только сведения из присланных документов, фото и описания. НИЧЕГО не выдумывай: производителя, товарный знак, модель, артикул, количество, вес. Чего нет — пиши [УТОЧНИТЬ: что именно].
4. Если в документах китайские наименования — переведи на русский; название производителя приведи в латинской транслитерации, как в документах.
5. Учитывай особые требования к отдельным категориям (товары, подлежащие маркировке; подакцизные; товары с серийными номерами; бывшие в употреблении) — если применимо, укажи в описании и в замечаниях.
6. Пиши по-русски, без иероглифов и без Markdown.

В конце обязательно вызови submit_g31 с результатом по всем товарам. Ответ текстом не нужен."""


async def describe_g31(content: list[dict]) -> dict:
    """Описание товаров для графы 31 ДТ. Возвращает {'items': [...], 'summary': str}."""
    data = await run_structured(
        content, G31_SYSTEM,
        "Составь описание для графы 31 ДТ по каждому товару ниже. В конце вызови submit_g31.",
        G31_SEARCH_TOOL, G31_SUBMIT,
    )
    return _validate(data, G31_ITEM)


# ================================================================ пакет документов

DOC_TYPES = [
    "Инвойс (счёт-фактура)", "Проформа-инвойс", "Спецификация", "Упаковочный лист", "Контракт",
    "Дополнительное соглашение / приложение к контракту", "Экспортная декларация КНР",
    "Транзитная декларация", "Декларация на товары (ДТ)", "CMR (международная автомобильная накладная)",
    "Железнодорожная накладная (СМГС)", "Коносамент", "Авианакладная", "Сертификат происхождения",
    "Сертификат соответствия ЕАЭС", "Декларация о соответствии ЕАЭС", "Свидетельство о госрегистрации",
    "Разрешение / лицензия", "Ветеринарный / фитосанитарный сертификат", "Сертификат качества / паспорт качества",
    "Техническое описание / паспорт изделия", "Платёжный документ", "Счёт за перевозку / страховка",
    "Доверенность", "Письмо / пояснения", "Прочее",
]

PKG_SITES = ["alta.ru", "tks.ru", "consultant.ru", "customs.gov.ru", "kgd.gov.kz", "adilet.zan.kz", "eec.eaeunion.org"]
PKG_SEARCH_TOOL = {**SEARCH_TOOL, "max_uses": 5, "allowed_domains": PKG_SITES}

_PART = {
    "type": "object",
    "additionalProperties": False,
    "required": ["file", "page_from", "page_to"],
    "properties": {
        "file": {"type": "integer", "description": "Номер файла из заголовка «Файл №N»"},
        "page_from": {"type": "integer", "description": "Первая страница документа в этом файле (с 1)"},
        "page_to": {"type": "integer", "description": "Последняя страница документа в этом файле"},
    },
}

PKG_DOC = {
    "type": "object",
    "additionalProperties": False,
    "required": ["doc_type", "title", "number", "date", "parties", "language", "parts",
                 "g44_code", "g44_code_confirmed", "key_data"],
    "properties": {
        "doc_type": {"type": "string", "enum": DOC_TYPES},
        "title": {"type": "string", "description": "Имя для файла, например «Инвойс № 2026-118 от 03.12.2026». Без кавычек и слэшей."},
        "number": {"type": "string", "description": "Номер документа или «—»"},
        "date": {"type": "string", "description": "Дата документа ДД.ММ.ГГГГ или «—»"},
        "parties": {"type": "string", "description": "Кто выдал / стороны (кратко, латиницей или по-русски)"},
        "language": {"type": "string", "description": "Язык документа"},
        "parts": {"type": "array", "items": _PART, "description": "Где лежат страницы документа"},
        "g44_code": {"type": "string", "description": "Код вида документа для графы 44 ДТ по классификатору видов документов (Решение КТС № 378), или «—»"},
        "g44_code_confirmed": {"type": "boolean", "description": "true — код проверен поиском"},
        "key_data": {"type": "string", "description": "Ключевые сведения: суммы и валюта, условия поставки, места, вес брутто/нетто, номера ТС/контейнеров, ссылки на контракт/инвойс"},
    },
}

PKG_CHECK = {
    "type": "object",
    "additionalProperties": False,
    "required": ["field", "values", "status"],
    "properties": {
        "field": {"type": "string", "description": "Что сверяем: отправитель, получатель, номер/дата контракта, номер инвойса, стоимость и валюта, условия поставки, количество мест, вес брутто, вес нетто, количество товара, номера ТС/контейнера, страна происхождения, наименования товаров"},
        "values": {"type": "string", "description": "Значения в разных документах: «Инвойс: …; CMR: …; Упак. лист: …»"},
        "status": {"type": "string", "enum": ["совпадает", "расхождение", "нет данных"]},
    },
}

PKG_SUBMIT = {
    "name": "submit_package",
    "description": "Отправить результат разбора пакета документов. Вызывается один раз в конце.",
    "strict": True,
    "input_schema": {
        "type": "object",
        "additionalProperties": False,
        "required": ["documents", "checks", "missing_documents", "conclusion"],
        "properties": {
            "documents": {"type": "array", "items": PKG_DOC},
            "checks": {"type": "array", "items": PKG_CHECK},
            "missing_documents": {"type": "string", "description": "Каких документов не хватает для выпуска (с учётом товара и вида процедуры), или «—»"},
            "conclusion": {"type": "string", "description": "Итог для декларанта: что исправить или запросить до подачи ДТ"},
        },
    },
}

PKG_SYSTEM = """Ты — опытный таможенный декларант (ЕАЭС, Республика Казахстан). Тебе прислали пакет сопроводительных документов груза — один или несколько файлов (PDF с многими документами подряд, фото страниц, Word/Excel).

Задачи:
1. Разбери пакет на отдельные документы. Для каждого укажи тип, номер, дату, стороны и точно — где лежат его страницы (номер файла и диапазон страниц внутри файла). Документ может занимать несколько файлов (например, фото страниц). Каждая страница должна попасть ровно в один документ; пустые и служебные страницы прикрепляй к соседнему документу. Копии одного документа — отдельными документами.
2. Для каждого документа укажи код вида документа для графы 44 ДТ по классификатору видов документов (Решение КТС № 378). Сверь коды поиском; если не удалось подтвердить — g44_code_confirmed = false.
3. Сверь документы между собой: отправитель, получатель, номер и дата контракта, номер инвойса, стоимость и валюта, условия поставки, количество мест, вес брутто и нетто, количество товара, номера ТС/контейнеров, страна происхождения, наименования товаров. Любое расхождение — статус «расхождение» с указанием значений.
4. Укажи, каких документов не хватает для выпуска, и дай итог: что исправить или запросить до подачи ДТ.

Пиши по-русски, без Markdown. Не выдумывай: чего нет в документах — «—» или «нет данных».
В конце обязательно вызови submit_package. Ответ текстом не нужен."""


async def analyze_package(content: list[dict]) -> dict:
    data = await run_structured(
        content, PKG_SYSTEM,
        "Разбери этот пакет документов, сверь их и вызови submit_package.",
        PKG_SEARCH_TOOL, PKG_SUBMIT,
    )
    if not isinstance(data, dict) or not data.get("documents"):
        raise ValueError("Не удалось распознать документы в пакете.")
    data.setdefault("checks", [])
    data.setdefault("missing_documents", "—")
    data.setdefault("conclusion", "")
    return data


# ================================================================ расчёт таможенных платежей

CALC_SITES = TNVED_SITES + ["consultant.ru", "customs.gov.ru"]
CALC_SEARCH_TOOL = {**SEARCH_TOOL, "max_uses": 12, "allowed_domains": CALC_SITES}

CALC_ITEM = {
    "type": "object",
    "additionalProperties": False,
    "required": ["name", "tnved_code", "value", "currency", "qty", "qty_unit", "duty_rule", "duty_adv_pct",
                 "duty_spec_amount", "duty_spec_currency", "duty_spec_unit", "duty_confirmed", "duty_source",
                 "excise_pct", "excise_specific_kzt", "excise_unit", "vat_pct", "notes"],
    "properties": {
        "name": {"type": "string"},
        "tnved_code": {"type": "string", "description": "10 цифр; если не дан — подбери"},
        "value": {"type": "number", "description": "Таможенная стоимость товара в валюте (если дана только цена по инвойсу — она, и укажи это в notes)"},
        "currency": {"type": "string", "description": "ISO-код валюты стоимости: USD, EUR, CNY, JPY, RUB, KZT…"},
        "qty": {"type": "number", "description": "Количество в единице, к которой привязана специфическая ставка или акциз (кг, шт, л, пар…); 0 если не нужно"},
        "qty_unit": {"type": "string"},
        "duty_rule": {"type": "string", "enum": ["адвалорная", "специфическая", "комбинированная: большая из", "комбинированная: сумма", "беспошлинно"]},
        "duty_adv_pct": {"type": "number", "description": "Адвалорная часть ставки в %, 0 если нет"},
        "duty_spec_amount": {"type": "number", "description": "Специфическая часть ставки на единицу, 0 если нет"},
        "duty_spec_currency": {"type": "string", "description": "Валюта специфической ставки (обычно EUR)"},
        "duty_spec_unit": {"type": "string", "description": "За какую единицу специфическая ставка"},
        "duty_confirmed": {"type": "boolean", "description": "Ставка подтверждена поиском по ЕТТ ЕАЭС"},
        "duty_source": {"type": "string", "description": "Ставка текстом, как в ЕТТ, и где проверено"},
        "excise_pct": {"type": "number", "description": "Акциз в % (если адвалорный), 0 если нет"},
        "excise_specific_kzt": {"type": "number", "description": "Акциз в тенге за единицу qty_unit, 0 если нет"},
        "excise_unit": {"type": "string"},
        "vat_pct": {"type": "number", "description": "Ставка НДС при ввозе в РК, %; 0 если товар освобождён (укажи основание в notes)"},
        "notes": {"type": "string", "description": "Допущения, льготы, преференции, антидемпинговые пошлины, что проверить"},
    },
}

CALC_SUBMIT = {
    "name": "submit_calc",
    "description": "Отправить параметры для расчёта платежей. Сами суммы посчитает программа по курсу НБ РК.",
    "strict": True,
    "input_schema": {
        "type": "object",
        "additionalProperties": False,
        "required": ["items", "calc_date", "fee_kzt", "fee_basis", "fee_confirmed", "assumptions"],
        "properties": {
            "items": {"type": "array", "items": CALC_ITEM},
            "calc_date": {"type": "string", "description": "Дата для курса ДД.ММ.ГГГГ, если пользователь её указал; иначе пустая строка"},
            "fee_kzt": {"type": "number", "description": "Таможенный сбор за таможенные операции в тенге за декларацию (по законодательству РК на дату)"},
            "fee_basis": {"type": "string", "description": "Как определён сбор и где проверено"},
            "fee_confirmed": {"type": "boolean"},
            "assumptions": {"type": "string", "description": "Общие допущения расчёта: что включено в таможенную стоимость, чего не хватает"},
        },
    },
}

CALC_SYSTEM = """Ты — таможенный декларант (ввоз в Республику Казахстан, ЕАЭС). Нужно подготовить параметры для расчёта таможенных платежей: ввозная таможенная пошлина по ЕТТ ЕАЭС, акциз (если товар подакцизный), НДС при ввозе в РК, таможенный сбор.

Правила:
- Ставки пошлин, НДС, акцизов и сбора проверяй поиском по справочникам, не по памяти. Не удалось подтвердить — duty_confirmed/fee_confirmed = false.
- Сам ничего не считай в тенге: программа сама пересчитает по официальному курсу НБ РК и посчитает суммы. Тебе нужно только вернуть стоимость, валюту, количество и ставки.
- Если код ТН ВЭД не указан — подбери его по описанию и отметь это в notes.
- Если дана цена по инвойсу, а не таможенная стоимость, — используй её и напиши в notes и assumptions, что расходы на перевозку до границы ЕАЭС, страхование и т.п. (ст. 40 ТК ЕАЭС) не учтены.
- Учти тарифные преференции, если страна происхождения и документы это позволяют, и антидемпинговые/компенсационные пошлины, если они есть, — в notes.
- Пиши по-русски, без Markdown.

В конце вызови submit_calc. Ответ текстом не нужен."""


async def calc_params(content: list[dict]) -> dict:
    data = await run_structured(content, CALC_SYSTEM,
                                "Подготовь параметры расчёта таможенных платежей и вызови submit_calc.",
                                CALC_SEARCH_TOOL, CALC_SUBMIT)
    if not isinstance(data, dict) or not data.get("items"):
        raise ValueError("Не удалось определить товары и стоимость. Укажите код (или описание), стоимость и валюту.")
    return data


# ================================================================ проверка ДТ перед подачей

DTCHECK_ROW = {
    "type": "object",
    "additionalProperties": False,
    "required": ["graph", "graph_name", "dt_value", "docs_value", "status", "comment"],
    "properties": {
        "graph": {"type": "string", "description": "Номер графы, для товарных граф — «31 (товар 2)»"},
        "graph_name": {"type": "string"},
        "dt_value": {"type": "string", "description": "Что указано в ДТ"},
        "docs_value": {"type": "string", "description": "Что следует из документов (с указанием документа)"},
        "status": {"type": "string", "enum": ["ошибка", "предупреждение", "в порядке", "нет данных"]},
        "comment": {"type": "string", "description": "В чём проблема и как исправить"},
    },
}

DTCHECK_SUBMIT = {
    "name": "submit_dtcheck",
    "description": "Отправить результат проверки ДТ. Вызывается один раз в конце.",
    "strict": True,
    "input_schema": {
        "type": "object",
        "additionalProperties": False,
        "required": ["rows", "summary"],
        "properties": {
            "rows": {"type": "array", "items": DTCHECK_ROW},
            "summary": {"type": "string", "description": "Итог: можно ли подавать, критичные ошибки, что исправить в первую очередь"},
        },
    },
}

DTCHECK_SYSTEM = """Ты — опытный таможенный декларант и проверяющий (ЕАЭС, Республика Казахстан). Тебе прислали черновик декларации на товары (ДТ) — распечатку, PDF или выгрузку из программы декларанта (например, «Сектор+») — и сопроводительные документы.

Проверь ДТ перед подачей:
1. Сверь графы ДТ с документами: 2 (отправитель), 8 (получатель), 9, 14 (декларант), 11, 15/16/17 (страны), 18/21 (ТС), 20 (условия поставки), 22 (валюта и сумма по счёту), 23 (курс — сверь с официальным курсом НБ РК на дату, если указана), 31 (описание товара: соответствие документам и Порядку заполнения — Решение КТС № 257), 33 (код ТН ВЭД соответствует описанию), 34, 35/38 (вес брутто/нетто: сумма по товарам = итог, совпадает с упаковочным листом и CMR), 41, 42 (цена), 44 (перечень документов, коды видов, номера и даты), 45/46, 47 (исчисление платежей — ставки и арифметика).
2. Проверь внутреннюю согласованность: суммы по товарам и итоги, количество товаров (графа 5) и мест (графа 6).
3. Для правил заполнения и ставок используй поиск по справочникам.
4. По каждой проверенной графе — строка с результатом. Не выдумывай значения: если чего-то нет — «нет данных».
Пиши по-русски, без Markdown. В конце вызови submit_dtcheck."""


async def check_dt(content: list[dict]) -> dict:
    data = await run_structured(content, DTCHECK_SYSTEM,
                                "Проверь ДТ по документам и вызови submit_dtcheck.",
                                G31_SEARCH_TOOL, DTCHECK_SUBMIT)
    if not isinstance(data, dict) or not data.get("rows"):
        raise ValueError("Не удалось найти ДТ во входных данных. Пришлите черновик ДТ вместе с документами.")
    return data


# ================================================================ данные для заполнения ДТ (Сектор+)

DTFILL_HEADER = {
    "type": "object",
    "additionalProperties": False,
    "required": ["graph", "name", "value", "source"],
    "properties": {
        "graph": {"type": "string"},
        "name": {"type": "string"},
        "value": {"type": "string", "description": "Значение для графы; чего нет — [УТОЧНИТЬ: ...]"},
        "source": {"type": "string", "description": "Из какого документа взято"},
    },
}

DTFILL_ITEM = {
    "type": "object",
    "additionalProperties": False,
    "required": ["g31", "g33", "g34", "g35", "g38", "g41_qty", "g41_unit", "g42", "g42_currency", "g44", "notes"],
    "properties": {
        "g31": {"type": "string", "description": "Описание товара для графы 31 по Порядку заполнения ДТ"},
        "g33": {"type": "string", "description": "Код ТН ВЭД ЕАЭС, 10 цифр"},
        "g34": {"type": "string", "description": "Код страны происхождения (буквенный, напр. CN)"},
        "g35": {"type": "string", "description": "Вес брутто, кг (число)"},
        "g38": {"type": "string", "description": "Вес нетто, кг (число)"},
        "g41_qty": {"type": "string", "description": "Количество в дополнительной единице (число) или пусто"},
        "g41_unit": {"type": "string"},
        "g42": {"type": "string", "description": "Цена товара по инвойсу (число)"},
        "g42_currency": {"type": "string", "description": "ISO-код валюты"},
        "g44": {"type": "string", "description": "Документы по товару: код вида / номер / дата, через «;»"},
        "notes": {"type": "string"},
    },
}

DTFILL_SUBMIT = {
    "name": "submit_dtfill",
    "description": "Отправить данные для заполнения ДТ. Вызывается один раз в конце.",
    "strict": True,
    "input_schema": {
        "type": "object",
        "additionalProperties": False,
        "required": ["header", "items", "notes"],
        "properties": {
            "header": {"type": "array", "items": DTFILL_HEADER},
            "items": {"type": "array", "items": DTFILL_ITEM},
            "notes": {"type": "string", "description": "Что уточнить перед заполнением, особенности"},
        },
    },
}

DTFILL_SYSTEM = """Ты — опытный таможенный декларант (ЕАЭС, Республика Казахстан, ввоз). По сопроводительным документам подготовь данные для заполнения декларации на товары (ДТ) в программе декларанта (например, «Сектор+»).

1. Общие графы: 1 (декларация — уточнить у пользователя, по умолчанию ИМ 40), 2, 3, 5, 6, 8, 9, 11, 14, 15, 16, 17, 18, 19, 20, 21, 22, 24, 25, 26, 29, 30, 54 — что можно определить из документов. Номера и названия граф — по Порядку заполнения ДТ (Решение КТС № 257); сверься поиском, если не уверен.
2. По каждому товару: графы 31, 33, 34, 35, 38, 41, 42, 44.
3. Только сведения из документов. Чего нет — [УТОЧНИТЬ: ...]. Числа — без пробелов, с точкой.
4. Графу 23 (курс) и графу 45 (таможенная стоимость в тенге) НЕ считай — это сделает программа по курсу НБ РК.
Пиши по-русски, без Markdown. В конце вызови submit_dtfill."""


async def fill_dt(content: list[dict]) -> dict:
    data = await run_structured(content, DTFILL_SYSTEM,
                                "Подготовь данные для заполнения ДТ и вызови submit_dtfill.",
                                G31_SEARCH_TOOL, DTFILL_SUBMIT)
    if not isinstance(data, dict) or not data.get("items"):
        raise ValueError("Не удалось найти товары в документах.")
    return data
