"""WhatsApp Cloud API webhook and channel-specific conversation flow."""

import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import time
from collections import OrderedDict, deque
from dataclasses import dataclass
from datetime import date
from html.parser import HTMLParser
from pathlib import PurePosixPath

from aiohttp import ClientSession, ClientTimeout, FormData, web

import billing
import claude_calls as ai
import nbk_rates
import reports
import security
from files_in import file_to_blocks
from translation_pdf import clean_html, translation_pdf

log = logging.getLogger(__name__)
GRAPH = "https://graph.facebook.com/v25.0"
MAX_DOWNLOAD = 20 * 1024 * 1024
MAX_AGE = 7 * 86400
# Сколько задач Claude WhatsApp выполняет одновременно (у Telegram свой AI_PARALLEL в другом контейнере).
# На сервере 2 ГБ: по умолчанию 2, чтобы вместе с Telegram не упереться в память.
WA_AI_PARALLEL = max(1, int(os.environ.get("WA_AI_PARALLEL", "2")))
MAX_PENDING_PER_USER = 10   # сообщений одного номера в очереди
MAX_PENDING_TOTAL = 500     # всего сообщений в очереди; больше — 503, Meta повторит позже
ROWS = {
    "translate": "Перевод в PDF",
    "translate_analysis": "Перевод и анализ",
    "tnved": "Коды ТН ВЭД",
    "g31": "Графа 31",
    "dtcheck": "Проверка ДТ",
    "rates": "Курсы НБ РК",
    "cabinet": "Кабинет",
}
REPORTS = {
    "tnved": (ai.analyze_tnved, reports.tnved_xlsx, reports.tnved_pdf),
    "g31": (ai.describe_g31, reports.g31_xlsx, reports.g31_pdf),
    "dtcheck": (ai.check_dt, reports.dtcheck_xlsx, reports.dtcheck_pdf),
}
MIME_TYPES = {
    "pdf": "application/pdf",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
}


@dataclass(frozen=True)
class User:
    phone: str
    first_name: str
    last_name: str = ""

    @property
    def id(self) -> int:
        # Prefix -91 stays within signed SQLite INTEGER for E.164 numbers.
        return -int(f"91{self.phone}")

    @property
    def username(self) -> str:
        return f"wa_{self.phone}"


@dataclass
class Conversation:
    mode: str = ""
    rates_date: date | None = None


class TranslationText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []

    def handle_data(self, data):
        if data.strip() or "\n" not in data:
            self.parts.append(data)

    def handle_starttag(self, tag, attrs):
        if tag == "br":
            self.parts.append("\n")
        elif tag == "tr":
            self.parts.append("| ")
        elif tag == "table":
            self.parts.append("\n")
        elif tag in {"h1", "h2", "h3"}:
            self.parts.append("\n## ")

    def handle_endtag(self, tag):
        if tag in {"td", "th"}:
            self.parts.append(" | ")
        elif tag in {"h1", "h2", "h3", "p", "div", "section", "table", "li"}:
            self.parts.append("\n")
        elif tag == "tr":
            self.parts.append("\n")


class WhatsApp:
    def __init__(self, token, phone_id, verify_token, secret):
        self.token = token
        self.phone_id = phone_id
        self.verify_token = verify_token.encode()
        self.secret = secret.encode()
        # своя очередь у каждого номера: сообщения одного человека идут по порядку,
        # а долгий перевод одного клиента не задерживает остальных
        self.pending: dict[str, deque] = {}
        self.tasks: set[asyncio.Task] = set()
        self.ai = asyncio.Semaphore(WA_AI_PARALLEL)
        self.seen = OrderedDict()
        self.conversations = OrderedDict()

    async def lifecycle(self, app):
        billing.init_db()
        security.init_blocklist(billing.DB_PATH)
        async with ClientSession(
            headers={"Authorization": f"Bearer {self.token}"},
            timeout=ClientTimeout(total=60),
            raise_for_status=True,
        ) as self.http:
            try:
                yield
            finally:
                if self.tasks:
                    _, alive = await asyncio.wait(set(self.tasks), timeout=25)
                    if alive:
                        log.warning("WhatsApp shutdown: %d tasks still running, cancelling", len(alive))
                    for task in alive:
                        task.cancel()
                    await asyncio.gather(*alive, return_exceptions=True)

    async def graph(self, method, path, **kwargs):
        async with self.http.request(method, f"{GRAPH}/{path}", **kwargs) as response:
            return await response.json(content_type=None)

    async def send(self, phone, kind, content):
        await self.graph("POST", f"{self.phone_id}/messages", json={
            "messaging_product": "whatsapp", "to": phone, "type": kind, kind: content,
        })

    async def text(self, phone, body):
        for offset in range(0, len(body), 2000):
            await self.send(phone, "text", {"body": body[offset:offset + 2000]})

    async def menu(self, phone):
        await self.send(phone, "interactive", {
            "type": "list",
            "body": {"text": "Выберите действие."},
            "action": {
                "button": "Открыть меню",
                "sections": [{"rows": [{"id": key, "title": title} for key, title in ROWS.items()]}],
            },
        })

    async def download(self, media):
        media_id = media.get("id", "")
        if not re.fullmatch(r"[0-9]+", media_id):
            raise ValueError("Не удалось определить файл.")
        info = await self.graph("GET", media_id, params={"phone_number_id": self.phone_id})
        if int(info.get("file_size") or 0) > MAX_DOWNLOAD:
            raise ValueError("Файл больше 20 МБ. Сожмите его или разделите на части.")
        data = bytearray()
        async with self.http.get(info["url"], allow_redirects=False) as response:
            if response.status != 200:
                raise RuntimeError("Media API did not return a file")
            async for chunk in response.content.iter_chunked(65536):
                data.extend(chunk)
                if len(data) > MAX_DOWNLOAD:
                    raise ValueError("Файл больше 20 МБ. Сожмите его или разделите на части.")
        mime = info.get("mime_type") or media.get("mime_type", "")
        return bytes(data), mime

    async def document(self, phone, title, ext, data, caption=None):
        filename = f"{title}.{ext}"
        form = FormData()
        form.add_field("messaging_product", "whatsapp")
        form.add_field("type", MIME_TYPES[ext])
        form.add_field("file", data, filename=filename, content_type=MIME_TYPES[ext])
        uploaded = await self.graph("POST", f"{self.phone_id}/media", data=form)
        document = {"id": uploaded["id"], "filename": filename}
        if caption:
            document["caption"] = caption
        await self.send(phone, "document", document)

    async def verify(self, request):
        q = request.query
        if (q.get("hub.mode") == "subscribe" and "hub.challenge" in q
                and hmac.compare_digest(q.get("hub.verify_token", "").encode(), self.verify_token)):
            return web.Response(text=q["hub.challenge"])
        raise web.HTTPForbidden()

    async def webhook(self, request):
        raw = await request.read()
        expected = "sha256=" + hmac.new(self.secret, raw, hashlib.sha256).hexdigest()
        signature = request.headers.get("X-Hub-Signature-256", "")
        if not hmac.compare_digest(signature.encode(), expected.encode()):
            raise web.HTTPForbidden()
        try:
            payload = json.loads(raw)
        except (ValueError, UnicodeError):
            raise web.HTTPBadRequest() from None
        if not isinstance(payload, dict):
            raise web.HTTPBadRequest()
        if payload.get("object") != "whatsapp_business_account":
            return web.Response()

        now = time.monotonic()
        while self.seen and (next(iter(self.seen.values())) < now - MAX_AGE or len(self.seen) >= 50000):
            self.seen.popitem(last=False)

        for entry in payload.get("entry", []):
            for change in entry.get("changes", []):
                value = change.get("value", {})
                if (change.get("field") != "messages"
                        or value.get("metadata", {}).get("phone_number_id") != self.phone_id):
                    continue
                names = {c["wa_id"]: c.get("profile", {}).get("name", "")
                         for c in value.get("contacts", []) if "wa_id" in c}
                for message in value.get("messages", []):
                    phone, message_id = message.get("from", ""), message.get("id")
                    if (not re.fullmatch(r"[1-9][0-9]{0,14}", phone)
                            or not message_id or message_id in self.seen):
                        continue
                    user = User(phone, names.get(phone) or f"+{phone}")
                    verdict = self.gate(user)
                    if verdict != "drop":
                        if sum(len(q) for q in self.pending.values()) >= MAX_PENDING_TOTAL:
                            raise web.HTTPServiceUnavailable()
                        self.enqueue(user, message, verdict)
                    self.seen[message_id] = now
        return web.Response()

    def gate(self, user) -> str:
        """Блок-лист (общий с Telegram: /block -91…) и антифлуд, как в Telegram-боте."""
        if billing.is_admin(user.id):
            return "ok"
        if security.blocked_in_db(user.id):
            return "drop"
        verdict = security.rate_check(user.id)
        if verdict == "block":
            log.warning("WhatsApp auto-block for flood: %s", user.id)
        if verdict != "drop" and len(self.pending.get(user.phone, ())) >= MAX_PENDING_PER_USER:
            return "drop"
        return verdict

    def enqueue(self, user, message, verdict):
        queue = self.pending.get(user.phone)
        if queue is not None:
            queue.append((user, message, verdict))
            return
        self.pending[user.phone] = deque([(user, message, verdict)])
        task = asyncio.create_task(self.run_user(user.phone))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def run_user(self, phone):
        queue = self.pending[phone]
        try:
            while queue:
                user, message, verdict = queue.popleft()
                await self.process(user, message, verdict)
        finally:
            self.pending.pop(phone, None)
            if len(self.tasks) <= 1:
                security.cleanup()

    async def process(self, user, message, verdict):
        try:
            if verdict == "slow":
                return await self.text(user.phone, "Слишком много сообщений подряд. Подождите минуту, пожалуйста.")
            if verdict == "block":
                return await self.text(
                    user.phone, f"Бот временно не отвечает вам {security.AUTOBLOCK_MIN} мин из-за слишком частых сообщений.")
            await self.handle(user, message)
        except Exception as exc:
            # HTTP exceptions can include signed media download URLs.
            log.warning("WhatsApp message failed (%s)", type(exc).__name__)
            try:
                await self.text(user.phone, "Не удалось обработать запрос. Попробуйте ещё раз или напишите «меню».")
            except Exception as send_error:
                log.warning("WhatsApp error response failed (%s)", type(send_error).__name__)

    async def cabinet(self, user, insufficient=False):
        row = billing.touch_user(user)
        lines = ["Личный кабинет", f"Номер: +{user.phone}", f"ID для пополнения: {user.id}",
                 f"Баланс: {billing.money(row['balance'])}"]
        if billing.is_free(user.id):
            lines.append("Доступ без списаний.")
        elif insufficient:
            lines.append(f"Для запуска задачи нужно {billing.money(billing.MIN_BALANCE)} на балансе.")
        for tx in billing.history(user.id, limit=5):
            if tx["kind"] in {"topup", "charge"}:
                lines.append(f"• {tx['action']}: {billing.money(tx['amount'])}")
        lines.extend([billing.PAY_INFO, "Чтобы выбрать действие, напишите «меню»."])
        await self.text(user.phone, "\n".join(lines))

    async def handle(self, user, message):
        phone = user.phone
        kind = message.get("type")
        text = message.get("text", {}).get("body", "").strip() if kind == "text" else ""
        billing.touch_user(user)
        state = self.conversations.setdefault(phone, Conversation())
        self.conversations.move_to_end(phone)
        if len(self.conversations) > 4096:
            self.conversations.popitem(last=False)
        if text.lower() in {"меню", "/menu", "/start", "старт"}:
            state.mode = ""
            return await self.menu(phone)
        if kind == "interactive":
            reply = message.get("interactive", {}).get("list_reply", {}).get("id")
            if reply not in ROWS:
                return await self.menu(phone)
            state.mode = reply
            if reply == "cabinet":
                return await self.cabinet(user)
            if reply == "rates":
                return await self.rates(phone, state, "")
            prompt = "Пришлите текст, фото или документ."
            if reply == "dtcheck":
                prompt = "Пришлите декларацию на товары или её текст."
            return await self.text(phone, f"{ROWS[reply]}. {prompt} Для смены действия напишите «меню».")
        if state.mode == "rates":
            return await self.rates(phone, state, text)
        if state.mode not in REPORTS and not state.mode.startswith("translate"):
            return await self.menu(phone)
        if not text and kind not in {"document", "image"}:
            return await self.text(phone, "Пришлите текст, фото или документ.")
        if not billing.can_pay(user):
            return await self.cabinet(user, insufficient=True)
        title = ROWS[state.mode]
        caption = ""
        if kind in {"document", "image"}:
            media = message[kind]
            try:
                data, mime = await self.download(media)
                name = PurePosixPath(media.get("filename", "").replace("\\", "/")).name or "Документ"
                blocks = await asyncio.to_thread(file_to_blocks, data, name, mime)
            except ValueError as exc:
                return await self.text(phone, str(exc))
            caption = media.get("caption", "").strip()
        else:
            blocks = [{"type": "text", "text": text}]
        mode = state.mode
        if self.ai.locked():
            await self.text(phone, f"{title}. Сейчас много запросов — ваш в очереди, начну, как освободится место.")
        else:
            await self.text(phone, f"{title}. Обрабатываю запрос…")
        async with self.ai, billing.charge(user, title) as charge:
            if mode.startswith("translate"):
                await self.translate(phone, mode, title, blocks, caption)
            else:
                if caption:
                    blocks.append({"type": "text", "text": caption})
                await self.analyze(phone, mode, title, blocks)
        if charge.balance is not None:
            await self.text(phone, charge.text())
        await self.menu(phone)

    async def translate(self, phone, mode, title, blocks, caption):
        analysis = mode == "translate_analysis"
        result = await ai.translate(blocks, os.environ.get("TARGET_LANG", "русский"), caption, analysis)
        fragment = result["translation"]
        pdf = await asyncio.to_thread(translation_pdf, fragment, result["source"], title)
        warning = "Перевод обрезан. Пришлите оставшиеся страницы отдельно." if result["truncated"] else None
        if analysis:
            parsed = TranslationText()
            parsed.feed(clean_html(fragment))
            parsed.close()
            docx = await asyncio.to_thread(reports.translation_docx, "".join(parsed.parts), title)
            await self.document(phone, title, "docx", docx, warning)
        await self.document(phone, title, "pdf", pdf, warning)
        summary = "\n\n".join(filter(None, (result["summary"], result["notes"])))
        if summary:
            await self.text(phone, summary)

    async def analyze(self, phone, mode, title, blocks):
        analyze, make_xlsx, make_pdf = REPORTS[mode]
        result = await analyze(blocks)
        xlsx = await asyncio.to_thread(make_xlsx, result, title)
        pdf = await asyncio.to_thread(make_pdf, result, title)
        await self.document(phone, title, "xlsx", xlsx)
        await self.document(phone, title, "pdf", pdf)
        if mode == "g31":
            for item in result["items"][:20]:
                await self.text(phone, f"{item['name']}\n{item['g31_text']}")
        elif mode == "tnved":
            lines = [f"{item['name']} — {ai.format_code(item['tnved_code'])}"
                     for item in result["items"][:15]]
            if lines:
                await self.text(phone, "\n".join(lines))
        elif result.get("summary"):
            await self.text(phone, result["summary"])

    async def rates(self, phone, state, text):
        conversion = re.fullmatch(r"(\d+(?:\s\d{3})*(?:[.,]\d+)?)\s+([a-zA-Z]{3})", text)
        if conversion:
            amount, code = conversion.groups()
            got, rates = await nbk_rates.get_rates_latest(state.rates_date)
            code = code.upper()
            if code not in rates:
                return await self.text(phone, f"Нет курса для {code}.")
            kzt = float(amount.replace(" ", "").replace(",", ".")) * rates[code]["per_unit"]
            return await self.text(phone, f"{amount} {code} = {kzt:,.2f} ₸ по курсу НБ РК на {got:%d.%m.%Y}.")
        requested = nbk_rates.parse_date(text)
        if requested is None:
            return await self.text(phone, "Введите дату (ДД.ММ.ГГГГ) или сумму с валютой (1500 CNY).")
        got, rates = await nbk_rates.get_rates_latest(requested)
        state.rates_date = got
        reply = nbk_rates.rates_message(got, rates)
        if got != requested:
            reply += f"\n\nНа {requested:%d.%m.%Y} показан последний доступный курс."
        await self.text(phone, reply + "\n\nВведите дату или сумму с валютой (1500 CNY).")


def create_app():
    keys = ("WA_TOKEN", "WA_PHONE_ID", "WA_VERIFY_TOKEN", "WA_APP_SECRET")
    settings = [os.environ.get(key, "").strip() for key in keys]
    missing = [key for key, value in zip(keys, settings) if not value]
    if missing:
        raise RuntimeError(f"Missing WhatsApp settings: {', '.join(missing)}")
    if not re.fullmatch(r"[0-9]+", settings[1]):
        raise RuntimeError("WA_PHONE_ID must be the numeric Meta phone number ID")
    channel = WhatsApp(*settings)
    app = web.Application()
    app.cleanup_ctx.append(channel.lifecycle)
    app.router.add_get("/webhook", channel.verify)
    app.router.add_post("/webhook", channel.webhook)
    return app


if __name__ == "__main__":
    security.setup_logging("%(asctime)s %(levelname)s %(name)s %(message)s")
    logging.getLogger("aiohttp.access").setLevel(logging.WARNING)
    web.run_app(create_app(), host="0.0.0.0", port=8080, access_log=None)
