"""
Telegram-бот для таможенных документов.

Кнопки меню:
  📄 Перевести документ    — фото/PDF/Excel/Word → сводка сообщением + перевод в PDF
  🔎 Подобрать код ТН ВЭД  — файл, фото товара (с описанием или без) или текст →
                             анализ с кодами ТН ВЭД ЕАЭС в Excel и/или PDF на выбор
  📝 Описание для графы 31 — то же на входе → готовый текст графы 31 ДТ
                             (в чате для копирования + Excel и/или PDF)
  🗂 Разобрать пакет       — PDF/ZIP/фото со всеми документами груза → каждый документ
                             отдельным файлом + опись (коды для графы 44) + сверка документов

Переменные окружения:
  TELEGRAM_BOT_TOKEN  — токен от @BotFather
  ANTHROPIC_API_KEY   — ключ Claude API (console.anthropic.com)
  ALLOWED_USERS       — Telegram ID через запятую: пользуются ботом бесплатно (владелец, сотрудники)
  ADMIN_IDS           — кто может пополнять балансы (/add); пусто = те же, что в ALLOWED_USERS
  PAY_INFO            — как оплатить (показывается в личном кабинете)
  MARKUP, MIN_BALANCE_KZT, WELCOME_BONUS_KZT, DB_PATH — см. billing.py и README
  TARGET_LANG         — язык перевода по умолчанию (по умолчанию «русский»)
"""

import asyncio
import html
import io
import logging
import os
import re
import zipfile
from datetime import datetime, timedelta, timezone
from functools import wraps

import anthropic
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup, Update
from telegram.constants import ChatAction
from telegram.ext import (
    Application,
    ApplicationHandlerStop,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    TypeHandler,
    filters,
)

import billing
import calc
import claude_calls as ai
import nbk_rates
import package
import reports
import security
from files_in import file_to_blocks
from translation_pdf import translation_pdf

# токен бота и ключ Claude вырезаются из всех строк лога, включая трейсбеки
security.setup_logging("%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("customs-bot")
logging.getLogger("fontTools").setLevel(logging.WARNING)  # шрифты PDF

BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
DEFAULT_LANG = os.environ.get("TARGET_LANG", "русский")
SUPPORT = os.environ.get("SUPPORT_USERNAME", "ytetemir").strip().lstrip("@")  # ваш Telegram для вопросов клиентов
# Ежедневный отчёт владельцу: время и часовой пояс (Алматы = UTC+5). REPORT_TIME= пусто — не присылать.
REPORT_TIME = os.environ.get("REPORT_TIME", "21:00").strip()
TZ = timezone(timedelta(hours=float(os.environ.get("TZ_OFFSET", "5"))))
MAX_FILE_MB = 20  # лимит Telegram Bot API на скачивание файлов
MAX_PENDING_ITEMS = 30     # сколько файлов/сообщений можно накопить в одном запросе (ТН ВЭД, графа 31, ДТ…)
MAX_REQUEST_MB = 28        # примерный объём данных одного запроса к Claude (лимит API — 32 МБ)

BTN_TRANSLATE = "📄 Перевод PDF"
BTN_TRANSLATE_PRO = "🔍 Перевод + анализ"
BTN_TNVED = "🔎 Код ТН ВЭД"
BTN_G31 = "📝 Графа 31"
BTN_PKG = "🗂 Разобрать пакет"
BTN_CALC = "🧮 Расчёт платежей"
BTN_DTCHECK = "✅ Проверка ДТ"
BTN_DTFILL = "📋 Данные для ДТ"
BTN_RATES = "💱 Курсы НБ РК"
BTN_HELP = "❓ Помощь"
BTN_CABINET = "👤 Кабинет"
MENU = ReplyKeyboardMarkup(
    [[BTN_TRANSLATE, BTN_TRANSLATE_PRO],
     [BTN_PKG],
     [BTN_TNVED, BTN_G31],
     [BTN_CALC, BTN_DTCHECK],
     [BTN_DTFILL, BTN_RATES],
     [BTN_CABINET, BTN_HELP]],
    resize_keyboard=True,
)
RATES_KB = InlineKeyboardMarkup([
    [InlineKeyboardButton("◀ Предыдущий день", callback_data="rates:prev"),
     InlineKeyboardButton("Все валюты", callback_data="rates:all")],
])
PKG_KB = InlineKeyboardMarkup([
    [InlineKeyboardButton("✅ Всё отправил — разобрать", callback_data="pkg:go")],
    [InlineKeyboardButton("✖ Очистить", callback_data="pkg:clear")],
])
PKG_MAX_FILES = 40
PKG_MAX_MB = 100           # суммарный размер одного пакета в памяти
STALE_MINUTES = 30         # брошенные пакеты и незавершённые запросы удаляются из памяти через столько минут

KINDS = {
    "tnved": {"title": "Подбор кодов ТН ВЭД ЕАЭС", "file": "ТН ВЭД",
              "wait": "🔎 Подбираю коды и сверяю со справочниками ТН ВЭД… Обычно 2–5 минут."},
    "g31": {"title": "Описание товаров для графы 31 ДТ", "file": "Графа 31",
            "wait": "📝 Составляю описание для графы 31 и сверяю с Порядком заполнения ДТ… Обычно 2–5 минут."},
    "calc": {"title": "Расчёт таможенных платежей", "file": "Расчёт платежей",
             "wait": "🧮 Проверяю ставки по ЕТТ ЕАЭС и беру курс НБ РК… Обычно 2–4 минуты."},
    "dtcheck": {"title": "Проверка ДТ перед подачей", "file": "Проверка ДТ",
                "wait": "✅ Сверяю ДТ с документами по графам… Обычно 3–6 минут."},
    "dtfill": {"title": "Данные для заполнения ДТ", "file": "Данные для ДТ",
               "wait": "📋 Собираю данные для граф ДТ из документов… Обычно 3–6 минут."},
}

PROMPTS = {
    "tnved": "🔎 Подбор кода ТН ВЭД ЕАЭС.\n\nПришлите:\n"
             "• файл — инвойс, спецификацию, декларацию (Excel, Word, PDF), в том числе с фото товаров внутри;\n"
             "• фото товара, этикетки или шильдика — можно с описанием в подписи;\n"
             "• или просто напишите описание товара. Можно всё вместе, несколькими сообщениями.\n\n"
             "Чем подробнее (материал, состав, назначение, размеры, мощность), тем точнее код. "
             "Если код уже есть — укажите его, я проверю.",
    "g31": "📝 Описание товара для графы 31 ДТ.\n\nПришлите:\n"
           "• инвойс, спецификацию, упаковочный лист (Excel, Word, PDF);\n"
           "• фото товара или этикетки — можно с описанием в подписи;\n"
           "• или просто напишите, что за товар.\n\n"
           "Если знаете код ТН ВЭД, производителя, модель, количество — укажите: описание будет точнее. "
           "Чего не хватит — помечу [УТОЧНИТЬ].",
    "calc": "🧮 Расчёт таможенных платежей (пошлина, акциз, НДС, сбор) по курсу НБ РК.\n\n"
            "Пришлите инвойс/спецификацию или напишите, например:\n"
            "8471300000 ноутбуки, 12 000 USD, 50 шт\n"
            "или: обувь кожаная 6403, 8 500 EUR, 300 пар, дата 12.12.2026\n\n"
            "Если известна таможенная стоимость (с перевозкой до границы и страховкой) — укажите её.",
    "dtcheck": "✅ Проверка ДТ перед подачей.\n\n"
               "Пришлите черновик ДТ (PDF или печатную форму из Сектор+, можно фото) и сопроводительные документы: "
               "инвойс, спецификацию, упаковочный лист, CMR, контракт… Можно несколькими сообщениями.\n"
               "Я сверю графы ДТ с документами и найду ошибки.",
    "dtfill": "📋 Данные для заполнения ДТ (для Сектор+).\n\n"
              "Пришлите сопроводительные документы груза: инвойс, спецификацию, упаковочный лист, CMR, контракт, "
              "сертификаты… Можно несколькими сообщениями или ZIP — лучше сначала разобрать пакет кнопкой «🗂 Разобрать пакет».\n"
              "Я подготовлю значения общих граф и граф по каждому товару — в Excel, чтобы переносить в Сектор+.",
}

MODE_BUTTONS = {BTN_TNVED: "tnved", BTN_G31: "g31", BTN_CALC: "calc", BTN_DTCHECK: "dtcheck", BTN_DTFILL: "dtfill"}

FORMAT_KB = InlineKeyboardMarkup([
    [InlineKeyboardButton("📊 Excel", callback_data="fmt:xlsx"),
     InlineKeyboardButton("📄 PDF", callback_data="fmt:pdf"),
     InlineKeyboardButton("📊 + 📄 Оба", callback_data="fmt:both")],
    [InlineKeyboardButton("✖ Отмена", callback_data="fmt:cancel")],
])

LANGS = {
    "ru": "русский", "en": "английский", "kz": "казахский",
    "uz": "узбекский", "kg": "кыргызский", "zh": "китайский",
}

HELP = (
    "Что я умею:\n\n"
    f"{BTN_TRANSLATE}\n"
    "Пришлите фото, скан, PDF, Excel или Word (например, китайскую декларацию). "
    "Многостраничный документ — несколькими фото одним альбомом. "
    "В ответ — полный перевод файлом PDF: каждый документ на своей странице, как оригинал. Самый дешёвый вариант.\n\n"
    f"{BTN_TRANSLATE_PRO}\n"
    "То же, плюс сводка сообщением (отправитель, получатель, товары, вес, стоимость) и проверка документа: "
    "несходящиеся суммы, веса, коды, неразборчивые места.\n\n"
    f"{BTN_TNVED}\n"
    "Нажмите кнопку и пришлите что угодно:\n"
    "• файл — инвойс, спецификацию, декларацию (Excel, Word, PDF);\n"
    "• фото товара или этикетки — с описанием в подписи или без;\n"
    "• просто текст с описанием товара.\n"
    "Если знаете код — укажите его, я проверю.\n"
    "Затем выберите формат отчёта: Excel или PDF. В отчёте — код ТН ВЭД ЕАЭС, обоснование по ОПИ, "
    "альтернативы, пошлина, НДС, нужные сертификаты, риски и что уточнить.\n\n"
    f"{BTN_G31}\n"
    "Пришлите так же: файл, фото или описание товара. Я составлю готовый текст графы 31 ДТ "
    "по Порядку заполнения (наименование, характеристики для классификации, производитель, "
    "товарный знак, марка, модель, артикул, количество, грузовые места). Текст придёт в чат — "
    "его удобно скопировать, — а также файлом Excel или PDF. Чего нет в документах — помечу [УТОЧНИТЬ].\n\n"
    f"{BTN_PKG}\n"
    "Пришлите все сопроводительные документы груза: один большой PDF, несколько файлов, ZIP-архив "
    "или фото страниц. Затем нажмите «Разобрать». Я разделю пакет и пришлю каждый документ отдельным "
    "файлом (инвойс, спецификация, упаковочный лист, контракт, CMR, транзитная декларация, сертификаты…), "
    "а также опись с кодами видов документов для графы 44 и сверку документов между собой: "
    "отправитель, получатель, суммы, места, вес, номера ТС — с указанием расхождений и чего не хватает.\n\n"
    f"{BTN_CALC}\n"
    "Код (или описание), стоимость, валюта, количество → пошлина по ЕТТ ЕАЭС, акциз, НДС, таможенный сбор "
    "в тенге по официальному курсу НБ РК. Суммы считает программа, ставки проверяются по справочникам.\n\n"
    f"{BTN_DTCHECK}\n"
    "Черновик ДТ из Сектор+ (PDF/фото) + документы → проверка каждой графы: ошибки, расхождения, как исправить.\n\n"
    f"{BTN_DTFILL}\n"
    "Документы груза → значения общих граф и граф по товарам (31, 33, 34, 35, 38, 41, 42, 44) в Excel для переноса в Сектор+.\n\n"
    f"{BTN_RATES}\n"
    "Официальные курсы доллара, евро, юаня, иены и рубля. На дату: /kurs 05.12.2026. "
    "Пересчёт: напишите «1500 CNY» в режиме курсов.\n\n"
    "Сменить язык перевода: /lang"
)


# ================================================================ общее

def support_row() -> list:
    return [[InlineKeyboardButton("💬 Написать владельцу", url=f"https://t.me/{SUPPORT}")]] if SUPPORT else []


CABINET_KB = InlineKeyboardMarkup([
    [InlineKeyboardButton("💰 Как пополнить", callback_data="cab:pay"),
     InlineKeyboardButton("📜 История", callback_data="cab:hist")],
    *support_row(),
])
HELP_KB = InlineKeyboardMarkup(support_row()) if SUPPORT else None
SUPPORT_LINE = (f"\n\n💬 Вопросы, пополнение баланса, что-то не работает — пишите: @{SUPPORT}" if SUPPORT else "")

PRICES_HINT = (
    "Оплата — по факту: после каждого запроса списывается его реальная стоимость. Примерно:\n"
    "• курсы НБ РК — бесплатно;\n"
    "• перевод в PDF — примерно 10–50 ₸;\n"
    "• перевод + анализ — 100–400 ₸;\n"
    "• код ТН ВЭД, графа 31, расчёт платежей — 150–500 ₸;\n"
    "• разбор пакета, проверка ДТ, данные для ДТ — 500–1 500 ₸.\n"
    "Сколько списано, бот пишет после каждого ответа."
)


def cabinet_text(user) -> str:
    row = billing.touch_user(user)
    if billing.is_free(user.id):
        status = "♾ Безлимитный доступ (владелец / сотрудник)."
    elif row["balance"] >= billing.MIN_BALANCE:
        status = f"✅ Доступ открыт. Баланс: {billing.money(row['balance'])}"
    else:
        status = (f"⛔ Баланс: {billing.money(row['balance'])}. Для работы нужно не меньше "
                  f"{billing.money(billing.MIN_BALANCE)} — пополните баланс.")
    return (f"👤 Личный кабинет\n\nВаш ID: {user.id}\n{status}\n\n{PRICES_HINT}\n\n"
            f"Курсы НБ РК, помощь и кабинет — бесплатно и без баланса.")


async def show_cabinet(update: Update, note: str = "") -> None:
    text = (note + "\n\n" if note else "") + cabinet_text(update.effective_user)
    await update.effective_message.reply_text(text, reply_markup=CABINET_KB)


async def need_funds(update: Update) -> bool:
    """True — можно запускать платную задачу. Иначе показывает кабинет и возвращает False."""
    if billing.can_pay(update.effective_user):
        return True
    await show_cabinet(update, "⛔ Недостаточно средств на балансе.")
    return False


async def on_cabinet_btn(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await q.answer()
    uid = update.effective_user.id
    if q.data == "cab:pay":
        return await q.message.reply_text(
            f"💰 Как пополнить баланс\n\n{billing.PAY_INFO}\n\n"
            f"При оплате назовите ваш ID: {uid}. После оплаты баланс пополнят вручную, и бот пришлёт уведомление."
        + SUPPORT_LINE
        )
    rows = billing.history(uid, 15)
    if not rows:
        return await q.message.reply_text("История пока пустая.")
    lines = []
    for r in rows:
        when = datetime.fromtimestamp(r["ts"]).strftime("%d.%m %H:%M")
        if r["kind"] == "topup":
            lines.append(f"{when}  +{billing.money(r['amount'])}  {r['action']}")
        elif r["kind"] == "charge":
            lines.append(f"{when}  −{billing.money(-r['amount'])}  {r['action']}")
        elif r["kind"] == "failed":
            lines.append(f"{when}  0 ₸  {r['action']} (ошибка, не списано)")
        else:
            lines.append(f"{when}  0 ₸  {r['action']}")
    await q.message.reply_text("📜 Последние операции:\n\n" + "\n".join(lines))


async def send_charge(ctx: ContextTypes.DEFAULT_TYPE, chat_id: int, ch: "billing.Charge") -> None:
    if ch.cost_usd:
        try:
            await ctx.bot.send_message(chat_id, ch.text())
        except Exception:  # noqa: BLE001
            pass


async def keep_typing(ctx: ContextTypes.DEFAULT_TYPE, chat_id: int, action=ChatAction.TYPING) -> None:
    try:
        while True:
            await ctx.bot.send_chat_action(chat_id, action)
            await asyncio.sleep(4)
    except asyncio.CancelledError:
        pass


# ================================================================ защита

async def notify_admins(bot_, text: str) -> None:
    for a in billing.ADMINS:
        try:
            await bot_.send_message(a, text, parse_mode="HTML")
        except Exception as e:  # noqa: BLE001
            log.warning("Notify admin %s failed: %s", a, e)


async def gate(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Срабатывает раньше всех обработчиков: группы и каналы, блок-лист, антифлуд.
    Если запрос отклонён — дальше он не идёт (ApplicationHandlerStop)."""
    u = update.effective_user
    chat = update.effective_chat
    if not u or not chat or chat.type != "private":
        raise ApplicationHandlerStop  # бот работает только в личных сообщениях
    if billing.is_admin(u.id):
        return
    if security.is_blocked(u.id):
        if update.callback_query:
            try:
                await update.callback_query.answer()
            except Exception:  # noqa: BLE001
                pass
        raise ApplicationHandlerStop
    msg = update.effective_message
    rc = security.rate_check(u.id, msg.media_group_id if msg and not update.callback_query else None)
    if rc == "ok":
        return
    if update.callback_query:
        try:
            await update.callback_query.answer("Слишком часто, подождите минуту")
        except Exception:  # noqa: BLE001
            pass
    if rc == "slow" and msg:
        await ctx.bot.send_message(chat.id, "⏳ Слишком много сообщений подряд. Подождите минуту, пожалуйста.")
    elif rc == "block":
        await ctx.bot.send_message(
            chat.id, f"⛔ Бот временно не отвечает вам {security.AUTOBLOCK_MIN} мин из-за слишком частых сообщений.")
        who = html.escape(f"@{u.username}" if u.username else (u.full_name or ""))
        await notify_admins(ctx.bot, f"⛔ Автоблок на {security.AUTOBLOCK_MIN} мин за флуд: <code>{u.id}</code> {who}\n"
                                     f"Заблокировать навсегда: /block {u.id}")
        log.warning("Auto-block for flood: %s", u.id)
    raise ApplicationHandlerStop


def one_at_a_time(fn):
    """Одна задача Claude на человека и общий лимит параллельных запросов (AI_PARALLEL).
    Проверка идёт до списания и до запуска: ничего не теряется и не оплачивается."""
    @wraps(fn)
    async def wrapper(update: Update, ctx: ContextTypes.DEFAULT_TYPE, *args, **kwargs):
        uid = update.effective_user.id
        if not security.try_lock(uid):
            text = "⏳ Ещё обрабатываю ваш прошлый запрос. Дождитесь ответа и пришлите снова."
            if update.callback_query:
                try:
                    return await update.callback_query.answer(text, show_alert=True)
                except Exception:  # noqa: BLE001
                    pass
            return await ctx.bot.send_message(update.effective_chat.id, text)
        try:
            if security.queue_full():
                await ctx.bot.send_message(update.effective_chat.id,
                                           "🕐 Сейчас много запросов — ваш в очереди, начну сразу, как освободится место.")
            async with security.ai_slot():
                return await fn(update, ctx, *args, **kwargs)
        finally:
            security.release(uid)
    return wrapper


def api_error_text(e: Exception) -> str:
    if isinstance(e, anthropic.RateLimitError):
        return "Слишком много запросов. Попробуйте через минуту."
    if isinstance(e, anthropic.AuthenticationError):
        log.error("Invalid ANTHROPIC_API_KEY")
        return "Ошибка ключа Claude API — сообщите владельцу бота."
    if isinstance(e, anthropic.BadRequestError):
        log.error("Bad request: %s", e.message)
        return "Claude не смог прочитать данные (файл слишком большой или повреждён)."
    if isinstance(e, anthropic.APIStatusError):
        log.error("API error %s: %s", e.status_code, e.message)
        return "Сервис Claude временно недоступен. Попробуйте позже."
    if isinstance(e, anthropic.APIConnectionError):
        return "Нет связи с Claude. Попробуйте позже."
    if isinstance(e, (ValueError, RuntimeError)):
        return f"⚠️ {e}"
    log.exception("Unexpected error", exc_info=e)
    return "Что-то пошло не так. Попробуйте ещё раз; если повторится — напишите владельцу."


def describe(msg) -> dict | None:
    if msg.photo:
        p = msg.photo[-1]  # самое большое разрешение
        return {"file_id": p.file_id, "size": p.file_size, "name": f"фото_{msg.message_id}.jpg", "mime": "image/jpeg"}
    if msg.document:
        d = msg.document
        return {"file_id": d.file_id, "size": d.file_size, "name": d.file_name or "документ", "mime": d.mime_type or ""}
    return None


async def load_blocks(ctx: ContextTypes.DEFAULT_TYPE, files: list[dict]) -> list[dict]:
    blocks = []
    for f in files:
        if f["size"] and f["size"] > MAX_FILE_MB * 1024 * 1024:
            raise ValueError(f"Файл больше {MAX_FILE_MB} МБ — Telegram не даёт боту его скачать.")
        tg_file = await ctx.bot.get_file(f["file_id"])
        data = bytes(await tg_file.download_as_bytearray())
        # разбор файлов (Excel, Word, фото, ZIP) — в отдельном потоке, чтобы бот не замирал для остальных
        blocks += await asyncio.to_thread(_file_blocks, data, f["name"], f["mime"])
    return blocks


def _file_blocks(data: bytes, name: str, mime: str) -> list[dict]:
    if not name.lower().endswith(".zip"):
        return file_to_blocks(data, name, mime)
    blocks = []
    for inner in package.expand([{"name": name, "mime": "", "data": data}]):
        try:
            blocks.append({"type": "text", "text": f"=== Файл «{inner['name']}» ==="})
            blocks += file_to_blocks(inner["data"], inner["name"], inner["mime"])
        except ValueError:
            blocks.append({"type": "text", "text": "(формат не читается)"})
    return blocks


def blocks_size(blocks: list[dict]) -> int:
    """Примерный объём content-блоков в байтах (base64 файлов + текст)."""
    n = 0
    for b in blocks:
        if b.get("type") == "text":
            n += len(b["text"].encode())
        else:
            n += len(b.get("source", {}).get("data", ""))
    return n


def html_to_text(h: str) -> str:
    """HTML перевода → простой текст: те же данные, но примерно на треть меньше токенов."""
    t = re.sub(r"(?i)</t[dh]>", " | ", h)
    t = re.sub(r"(?i)<br\s*/?>|</(p|div|tr|h1|h2|li|section|table)>", "\n", t)
    t = re.sub(r"<[^>]+>", "", t)
    t = html.unescape(t)
    t = re.sub(r"[ \t]+", " ", t)
    t = re.sub(r" ?\| ?\n", "\n", t)
    return re.sub(r"\n\s*\n+", "\n", t).strip()


def base_name(files: list[dict]) -> str:
    return os.path.splitext(files[0]["name"])[0] if files else "товар"


# ================================================================ перевод

@one_at_a_time
async def do_translate(update: Update, ctx: ContextTypes.DEFAULT_TYPE, files: list, caption: str,
                       analysis: bool = False) -> None:
    if not await need_funds(update):
        return
    chat_id = update.effective_chat.id
    status = await ctx.bot.send_message(chat_id, "📄 Получил, перевожу… Обычно это 1–3 минуты.")
    typing = asyncio.create_task(keep_typing(ctx, chat_id))
    try:
        blocks = await load_blocks(ctx, files)
        if blocks_size(blocks) > MAX_REQUEST_MB * 1024 * 1024:
            raise ValueError("Файл слишком большой для одного запроса. Разделите его на части.")
        lang = ctx.user_data.get("lang", DEFAULT_LANG)
        action = "Перевод + анализ" if analysis else "Перевод PDF"
        async with billing.charge(update.effective_user, action) as ch:
            res = await ai.translate(blocks, lang, caption, analysis)

        if analysis:
            text = f"✅ Перевод готов ({lang})\n\n" + (res["summary"] or "Сводка не сформирована — смотрите файл.")
            if res["notes"]:
                text += f"\n\n⚠️ Обратите внимание:\n{res['notes']}"
            for k in range(0, len(text), 4000):
                await ctx.bot.send_message(chat_id, text[k:k + 4000])

        name = base_name(files)
        await status.edit_text("📄 Перевод готов, собираю PDF…")
        pdf = await asyncio.to_thread(
            translation_pdf, res["translation"], res["source"], f"Перевод документа «{name}»")
        cap = "Перевод — каждый документ на своей странице"
        if res["truncated"]:
            cap = "⚠️ Перевод обрезан по длине: последние страницы не вошли. Пришлите их отдельно."
        await ctx.bot.send_document(chat_id, io.BytesIO(pdf), filename=f"{name} — перевод.pdf", caption=cap)
        ctx.user_data["last_translation"] = (name, res["translation"])
        ctx.user_data["last_translation_ts"] = datetime.now()
        await ctx.bot.send_message(
            chat_id, "Что сделать с товарами из этого документа?",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("🔎 Подобрать коды ТН ВЭД", callback_data="decl:tnved")],
                [InlineKeyboardButton("📝 Описание для графы 31", callback_data="decl:g31")],
            ]),
        )
        await status.delete()
        await send_charge(ctx, chat_id, ch)
    except Exception as e:  # noqa: BLE001
        await status.edit_text(api_error_text(e))
    finally:
        typing.cancel()


# ================================================================ ТН ВЭД

async def queue(update: Update, ctx: ContextTypes.DEFAULT_TYPE, blocks: list[dict], label: str, kind: str) -> None:
    """Добавляет данные о товаре в очередь и спрашивает формат отчёта."""
    if not await need_funds(update):
        return
    pend = ctx.user_data.get("pending")
    if not pend or pend["kind"] != kind:
        pend = ctx.user_data["pending"] = {"blocks": [], "label": label, "kind": kind}
    if pend.get("items", 0) >= MAX_PENDING_ITEMS or \
            blocks_size(pend["blocks"]) + blocks_size(blocks) > MAX_REQUEST_MB * 1024 * 1024:
        return await update.effective_message.reply_text(
            "⚠️ Для одного запроса данных уже достаточно — больше не помещается. "
            "Выберите формат отчёта для уже присланного, а остальное пришлите следующим запросом.",
            reply_markup=FORMAT_KB)
    pend["blocks"] += blocks
    pend["items"] = pend.get("items", 0) + 1
    ctx.user_data["pending_ts"] = datetime.now()
    added = len(pend["blocks"]) > len(blocks)
    await update.effective_message.reply_text(
        ("➕ Добавил к предыдущему. " if added else "✅ Принял. ")
        + "Можете дослать описание или ещё фото — или выберите формат отчёта:",
        reply_markup=FORMAT_KB,
    )


async def _run_kind(kind: str, blocks: list[dict]):
    """Анализ по типу задачи. Возвращает (result, make_xlsx, make_pdf, итоговое сообщение)."""
    if kind == "g31":
        r = await ai.describe_g31(blocks)
        return r, reports.g31_xlsx, reports.g31_pdf, \
            "✅ Готово. Текст для графы 31 — выше (нажмите на него, чтобы скопировать) и в файле."
    if kind == "calc":
        r = await calc.compute_payments(await ai.calc_params(blocks))
        return r, reports.calc_xlsx, reports.calc_pdf, calc.payments_message(r)
    if kind == "dtcheck":
        r = await ai.check_dt(blocks)
        bad = [x for x in r["rows"] if x["status"] == "ошибка"]
        warn = [x for x in r["rows"] if x["status"] == "предупреждение"]
        msg = f"✅ Проверка ДТ: ошибок — {len(bad)}, предупреждений — {len(warn)}.\n"
        msg += "".join(f"\n❌ Гр. {x['graph']}: {x['comment']}" for x in bad[:15])
        msg += "".join(f"\n⚠️ Гр. {x['graph']}: {x['comment']}" for x in warn[:10])
        msg += f"\n\n📝 {r['summary']}"
        return r, reports.dtcheck_xlsx, reports.dtcheck_pdf, msg
    if kind == "dtfill":
        r = await calc.enrich_dtfill(await ai.fill_dt(blocks))
        todo = sum(1 for h in r["header"] if "УТОЧНИТЬ" in h["value"].upper())
        return r, reports.dtfill_xlsx, reports.dtfill_pdf, (
            f"📋 Готово: общих граф — {len(r['header'])}, товаров — {len(r['items'])}. "
            f"Требуют уточнения: {todo} общ. граф (подсвечены жёлтым в Excel)."
        )
    r = await ai.analyze_tnved(blocks)
    lines = [f"{n}) {it['name']} — {ai.format_code(it['tnved_code'])} (уверенность: {it['confidence']})"
             for n, it in enumerate(r["items"][:15], 1)]
    if len(r["items"]) > 15:
        lines.append(f"…и ещё {len(r['items']) - 15} — в файле")
    return r, reports.tnved_xlsx, reports.tnved_pdf, \
        "✅ Готово:\n" + "\n".join(lines) + "\n\nПодробное обоснование — в файле."


async def on_format(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if update.callback_query.data == "fmt:cancel":
        return await _on_format(update, ctx)
    return await _on_format_locked(update, ctx)


async def _on_format(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await q.answer()
    fmt = q.data.split(":", 1)[1]
    pend = ctx.user_data.pop("pending", None)
    await q.edit_message_reply_markup(None)
    if fmt == "cancel":
        return await q.message.reply_text("Отменено. Пришлите новые данные или выберите действие в меню.", reply_markup=MENU)
    if not await need_funds(update):
        if pend:
            ctx.user_data["pending"] = pend  # после пополнения можно будет выбрать формат снова
            await q.message.reply_text("Данные сохранены. После пополнения выберите формат:", reply_markup=FORMAT_KB)
        return
    if not pend or not pend["blocks"]:
        return await q.message.reply_text("Нет данных — пришлите файл, фото или описание.")

    kind = pend["kind"]
    meta = KINDS[kind]
    chat_id = update.effective_chat.id
    status = await ctx.bot.send_message(chat_id, meta["wait"])
    typing = asyncio.create_task(keep_typing(ctx, chat_id, ChatAction.UPLOAD_DOCUMENT))
    try:
        async with billing.charge(update.effective_user, meta["title"]) as ch:
            result, make_xlsx, make_pdf, done = await _run_kind(kind, pend["blocks"])
        stamp = datetime.now().strftime("%d.%m.%Y")
        title = f"{meta['title']}: {pend['label']}"
        safe = re.sub(r'[\\/:*?"<>|\n]+', " ", pend["label"]).strip()[:60] or "товар"
        fname = f"{meta['file']} — {safe} — {stamp}"

        if kind == "g31":
            # готовые тексты — в чат, чтобы скопировать одним нажатием
            for n, it in enumerate(result["items"][:20], 1):
                head = f"<b>{n}) {html.escape(it['name'])}</b>"
                if it.get("tnved_code"):
                    head += f" — {ai.format_code(it['tnved_code'])}"
                body = f"{head}\n<pre>{html.escape(it['g31_text'][:3600])}</pre>"
                if it.get("missing") and it["missing"].strip() not in ("—", "-"):
                    body += f"\n⚠️ Уточнить: {html.escape(it['missing'][:300])}"
                await ctx.bot.send_message(chat_id, body, parse_mode="HTML")
            if len(result["items"]) > 20:
                await ctx.bot.send_message(chat_id, f"…и ещё {len(result['items']) - 20} — в файле")

        if fmt in ("xlsx", "both"):
            data = await asyncio.to_thread(make_xlsx, result, title)
            await ctx.bot.send_document(chat_id, io.BytesIO(data), filename=f"{fname}.xlsx")
        if fmt in ("pdf", "both"):
            data = await asyncio.to_thread(make_pdf, result, title)
            await ctx.bot.send_document(chat_id, io.BytesIO(data), filename=f"{fname}.pdf")

        for k in range(0, len(done), 4000):
            await ctx.bot.send_message(chat_id, done[k:k + 4000])
        await ctx.bot.send_message(chat_id, "Можете прислать следующие данные или выбрать действие в меню.",
                                   reply_markup=MENU)
        await status.delete()
        await send_charge(ctx, chat_id, ch)
    except Exception as e:  # noqa: BLE001
        await status.edit_text(api_error_text(e))
    finally:
        typing.cancel()


_on_format_locked = one_at_a_time(_on_format)


# ================================================================ курсы НБ РК

async def show_rates(update: Update, ctx: ContextTypes.DEFAULT_TYPE, d=None, all_codes: bool = False) -> None:
    try:
        got, rates = await nbk_rates.get_rates_latest(d)
    except Exception as e:  # noqa: BLE001
        log.warning("NBRK error: %s", e)
        return await update.effective_message.reply_text("Не удалось получить курсы с сайта Нацбанка. Попробуйте позже.")
    ctx.user_data["rates_date"] = got
    codes = sorted(rates) if all_codes else None
    text = nbk_rates.rates_message(got, rates, codes)
    if d and got != d:
        text += f"\n\n⚠️ На {d:%d.%m.%Y} курс ещё не установлен — показан последний доступный."
    text += "\n\nДругая дата — напишите её (например, 05.12.2026). Пересчёт — напишите сумму: «1500 CNY»."
    await update.effective_message.reply_text(text[:4000], reply_markup=RATES_KB)


async def on_rates_btn(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await q.answer()
    cur = ctx.user_data.get("rates_date")
    if q.data == "rates:prev":
        await show_rates(update, ctx, (cur or datetime.now().date()) - timedelta(days=1))
    else:
        await show_rates(update, ctx, cur, all_codes=True)


async def cmd_kurs(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    ctx.user_data["mode"] = "rates"
    d = nbk_rates.parse_date(" ".join(ctx.args)) if ctx.args else None
    if ctx.args and not d:
        return await update.effective_message.reply_text("Дата в формате ДД.ММ.ГГГГ, например: /kurs 05.12.2026")
    await show_rates(update, ctx, d)


async def rates_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE, text: str) -> None:
    """В режиме курсов: дата → курсы на дату; «1500 CNY» → пересчёт в тенге."""
    m = re.match(r"^\s*([\d\s.,]+)\s*([A-Za-z]{3})\s*$", text)
    if m:
        amount = float(re.sub(r"\s", "", m.group(1)).replace(",", "."))
        code = m.group(2).upper()
        got, rates = await nbk_rates.get_rates_latest(ctx.user_data.get("rates_date"))
        if code not in rates:
            return await update.effective_message.reply_text(f"Нет курса для {code}.")
        kzt = amount * rates[code]["per_unit"]
        amt = f"{amount:,.2f}".replace(",", " ")
        return await update.effective_message.reply_text(
            f"{amt} {code} = {calc.money(kzt)}\n(курс НБ РК на {got:%d.%m.%Y}: 1 {code} = {rates[code]['per_unit']:.4f} ₸)"
        )
    d = nbk_rates.parse_date(text)
    if d:
        return await show_rates(update, ctx, d)
    await update.effective_message.reply_text("Напишите дату (05.12.2026) или сумму с валютой (1500 CNY).")


async def on_decl(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await q.answer()
    last = ctx.user_data.get("last_translation")
    if not last:
        return await q.message.reply_text("Перевод не найден (бот перезапускался). Пришлите документ ещё раз.")
    name, tr = last
    kind = q.data.split(":", 1)[1]
    ctx.user_data["mode"] = kind
    ctx.user_data.pop("pending", None)
    await queue(update, ctx, [{"type": "text", "text": f"Перевод документа «{name}»:\n{html_to_text(tr)}"}], name, kind)


# ================================================================ входящие сообщения

# ================================================================ пакет документов

async def pkg_add(update: Update, ctx: ContextTypes.DEFAULT_TYPE, f: dict) -> None:
    if not ctx.user_data.get("pkg") and not await need_funds(update):
        return
    pkg = ctx.user_data.setdefault("pkg", [])
    ctx.user_data["pkg_ts"] = datetime.now()
    if len(pkg) >= PKG_MAX_FILES:
        return await update.effective_message.reply_text(f"Не больше {PKG_MAX_FILES} файлов за раз.")
    if sum(len(x["data"]) for x in pkg) + (f["size"] or 0) > PKG_MAX_MB * 1024 * 1024:
        return await update.effective_message.reply_text(
            f"Пакет больше {PKG_MAX_MB} МБ. Нажмите «Разобрать» для уже присланных файлов, остальные пришлите следующим пакетом.")
    if f["size"] and f["size"] > MAX_FILE_MB * 1024 * 1024:
        return await update.effective_message.reply_text(
            f"«{f['name']}» больше {MAX_FILE_MB} МБ — Telegram не даёт боту его скачать. Сожмите или разделите файл."
        )
    tg_file = await ctx.bot.get_file(f["file_id"])
    pkg.append({"name": f["name"], "mime": f["mime"], "data": bytes(await tg_file.download_as_bytearray())})
    # одно сообщение-счётчик, которое обновляется, а не спам на каждый файл
    text = f"📥 Получено файлов: {len(pkg)}. Пришлите остальные или нажмите «Разобрать»."
    old = ctx.user_data.get("pkg_msg")
    if old:
        try:
            await ctx.bot.edit_message_text(text, update.effective_chat.id, old, reply_markup=PKG_KB)
            return
        except Exception:  # noqa: BLE001 — сообщение могло быть удалено или не изменилось
            pass
    m = await update.effective_message.reply_text(text, reply_markup=PKG_KB)
    ctx.user_data["pkg_msg"] = m.message_id


async def on_pkg(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if update.callback_query.data == "pkg:clear":
        return await _on_pkg(update, ctx)
    return await _on_pkg_locked(update, ctx)


async def _on_pkg(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await q.answer()
    action = q.data.split(":", 1)[1]
    files = ctx.user_data.pop("pkg", [])
    ctx.user_data.pop("pkg_msg", None)
    await q.edit_message_reply_markup(None)
    if action == "clear":
        return await q.message.reply_text("Очищено. Пришлите документы заново.", reply_markup=MENU)
    if not files:
        return await q.message.reply_text("Файлов нет — пришлите документы пакета.")
    if not await need_funds(update):
        ctx.user_data["pkg"] = files  # файлы не теряем: после пополнения можно разобрать
        await q.message.reply_text("Файлы сохранены. После пополнения нажмите «Разобрать».", reply_markup=PKG_KB)
        return

    chat_id = update.effective_chat.id
    status = await ctx.bot.send_message(
        chat_id, f"🗂 Разбираю пакет ({len(files)} файл.) и сверяю документы… Обычно 2–6 минут."
    )
    typing = asyncio.create_task(keep_typing(ctx, chat_id, ChatAction.UPLOAD_DOCUMENT))
    try:
        units, blocks = await asyncio.to_thread(package.prepare, files)
        async with billing.charge(update.effective_user, "Разбор пакета документов") as ch:
            result = await ai.analyze_package(blocks)
        parts = await asyncio.to_thread(package.split, units, result["documents"])

        # 1) опись — сообщением
        lines = []
        for n, d in enumerate(result["documents"], 1):
            num = f" № {d['number']}" if d.get("number") not in (None, "", "—") else ""
            dt = f" от {d['date']}" if d.get("date") not in (None, "", "—") else ""
            lines.append(f"{n}) {d['doc_type']}{num}{dt}")
        await ctx.bot.send_message(chat_id, "📋 Найдено документов: " + str(len(lines)) + "\n" + "\n".join(lines)[:3800])

        # 2) каждый документ — отдельным файлом
        for name, data in parts:
            await ctx.bot.send_document(chat_id, io.BytesIO(data), filename=name)
            await asyncio.sleep(0.3)  # бережём лимиты Telegram

        # 3) сверка — сообщением
        bad = [c for c in result["checks"] if c["status"] == "расхождение"]
        nodata = [c for c in result["checks"] if c["status"] == "нет данных"]
        text = "🔍 Сверка документов\n"
        if bad:
            text += "\n❌ Расхождения:\n" + "\n".join(f"• {c['field']}: {c['values']}" for c in bad)
        else:
            text += "\n✅ Расхождений не найдено."
        if nodata:
            text += "\n\n⚠️ Нет данных: " + ", ".join(c["field"] for c in nodata)
        if result.get("missing_documents") and result["missing_documents"].strip() not in ("—", "-"):
            text += f"\n\n📎 Не хватает документов:\n{result['missing_documents']}"
        if result.get("conclusion"):
            text += f"\n\n📝 Итог:\n{result['conclusion']}"
        for k in range(0, len(text), 4000):
            await ctx.bot.send_message(chat_id, text[k:k + 4000])

        # 4) опись + сверка в Excel
        stamp = datetime.now().strftime("%d.%m.%Y")
        xlsx = reports.package_xlsx(result, parts, f"Опись и сверка документов пакета от {stamp}")
        await ctx.bot.send_document(chat_id, io.BytesIO(xlsx), filename=f"00 Опись и сверка документов — {stamp}.xlsx",
                                    caption="Опись (с кодами для графы 44), сверка и итог", reply_markup=MENU)
        await status.delete()
        await send_charge(ctx, chat_id, ch)
    except zipfile.BadZipFile:
        await status.edit_text("⚠️ ZIP-архив повреждён или зашифрован паролем.")
    except Exception as e:  # noqa: BLE001
        await status.edit_text(api_error_text(e))
    finally:
        typing.cancel()


_on_pkg_locked = one_at_a_time(_on_pkg)


ALBUMS: dict[str, dict] = {}  # несколько фото одним альбомом обрабатываем вместе


async def handle_files(update: Update, ctx: ContextTypes.DEFAULT_TYPE, files: list, caption: str) -> None:
    mode = ctx.user_data.get("mode")
    if mode in KINDS:
        try:
            blocks = await load_blocks(ctx, files)
        except Exception as e:  # noqa: BLE001
            return await update.effective_message.reply_text(api_error_text(e))
        if caption:
            blocks.append({"type": "text", "text": f"Описание от пользователя: {caption}"})
        is_img = files[0]["mime"].startswith("image/")
        label = (caption[:40].strip() if caption else "товар по фото") if is_img else base_name(files)
        return await queue(update, ctx, blocks, label or "товар", mode)
    await do_translate(update, ctx, files, caption, analysis=mode == "translate_pro")


async def on_file(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    f = describe(msg)
    if not f:
        return
    if ctx.user_data.get("mode") == "pkg":
        return await pkg_add(update, ctx, f)
    cap = (msg.caption or "").strip()
    gid = msg.media_group_id
    if not gid:
        return await handle_files(update, ctx, [f], cap)

    album = ALBUMS.setdefault(gid, {"files": [], "caption": "", "update": update})
    album["files"].append(f)
    if cap:
        album["caption"] = cap
    if len(album["files"]) == 1:
        await asyncio.sleep(2.5)  # ждём остальные части альбома
        album = ALBUMS.pop(gid)
        await handle_files(album["update"], ctx, album["files"], album["caption"])


async def on_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    text = (update.effective_message.text or "").strip()

    if text in MODE_BUTTONS:
        ctx.user_data["mode"] = MODE_BUTTONS[text]
        ctx.user_data.pop("pending", None)
        return await update.effective_message.reply_text(PROMPTS[MODE_BUTTONS[text]], reply_markup=MENU)
    if text == BTN_RATES:
        ctx.user_data["mode"] = "rates"
        return await show_rates(update, ctx)
    if text == BTN_PKG:
        ctx.user_data["mode"] = "pkg"
        ctx.user_data.pop("pkg", None)
        ctx.user_data.pop("pkg_msg", None)
        return await update.effective_message.reply_text(
            "🗂 Разбор пакета документов.\n\n"
            "Пришлите все сопроводительные документы груза — как удобно:\n"
            "• один PDF, где всё подряд (инвойс, спецификация, CMR, ТД, сертификаты…);\n"
            "• несколько файлов PDF / Word / Excel;\n"
            "• ZIP-архив;\n"
            "• фото страниц (можно альбомами).\n\n"
            "Когда всё отправите — нажмите «✅ Всё отправил — разобрать».",
            reply_markup=MENU,
        )
    if text == BTN_TRANSLATE:
        ctx.user_data["mode"] = "translate"
        ctx.user_data.pop("pending", None)
        return await update.effective_message.reply_text(
            "📄 Перевод в PDF. Пришлите фото, скан, PDF, Excel или Word.", reply_markup=MENU
        )
    if text == BTN_TRANSLATE_PRO:
        ctx.user_data["mode"] = "translate_pro"
        ctx.user_data.pop("pending", None)
        return await update.effective_message.reply_text(
            "🔍 Перевод + анализ: PDF-перевод, сводка и проверка расхождений. "
            "Пришлите фото, скан, PDF, Excel или Word.", reply_markup=MENU
        )
    if text == BTN_HELP:
        return await update.effective_message.reply_text(HELP + SUPPORT_LINE, reply_markup=HELP_KB or MENU)
    if text == BTN_CABINET:
        return await show_cabinet(update)

    mode = ctx.user_data.get("mode")
    if mode == "rates":
        return await rates_text(update, ctx, text)
    if mode == "pkg":
        return await update.effective_message.reply_text(
            "Пришлите файлы пакета (PDF, ZIP, фото, Word, Excel) или выберите другое действие в меню."
        )
    if mode in KINDS:
        if len(text) < 3:
            return await update.effective_message.reply_text("Опишите товар подробнее.")
        return await queue(update, ctx, [{"type": "text", "text": f"Описание от пользователя: {text}"}],
                           text[:40].strip(), mode)

    # режим перевода: длинный текст переводим, короткий — подсказка
    if len(text) < 30:
        return await update.effective_message.reply_text(
            "Пришлите документ для перевода или выберите действие в меню.", reply_markup=MENU
        )
    await translate_text(update, ctx, text, mode == "translate_pro")


@one_at_a_time
async def translate_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE, text: str, analysis: bool) -> None:
    if not await need_funds(update):
        return
    status = await update.effective_message.reply_text("Перевожу текст…")
    try:
        async with billing.charge(update.effective_user, "Перевод текста") as ch:
            res = await ai.translate([{"type": "text", "text": f"Текст документа:\n{text}"}],
                                     ctx.user_data.get("lang", DEFAULT_LANG), "", analysis)
        out = res["translation"]
        for k in range(0, len(out), 4000):
            await update.effective_message.reply_text(out[k:k + 4000])
        await status.delete()
        await send_charge(ctx, update.effective_chat.id, ch)
    except Exception as e:  # noqa: BLE001
        await status.edit_text(api_error_text(e))


# ================================================================ команды

WELCOME = (
    "👋 Здравствуйте, {name}!\n\n"
    "Я — помощник таможенного декларанта. Работаю с документами на китайском, английском и русском "
    "и экономлю часы ручной работы:\n\n"
    "📄 Перевожу документы — фото, сканы, PDF, Excel, Word. Перевод приходит в PDF в виде оригинала, "
    "а в режиме «🔍 Перевод + анализ» ещё и сводка с проверкой расхождений.\n"
    "🔎 Подбираю коды ТН ВЭД ЕАЭС с обоснованием, ставками пошлины и НДС, нужными сертификатами.\n"
    "📝 Готовлю текст графы 31 ДТ по Порядку заполнения.\n"
    "🗂 Разбираю пакет документов груза: делю на отдельные файлы, делаю опись для графы 44 и сверяю документы между собой.\n"
    "🧮 Считаю таможенные платежи по курсу НБ РК.\n"
    "✅ Проверяю ДТ перед подачей и 📋 готовлю данные для заполнения граф в Сектор+.\n"
    "💱 Показываю официальные курсы НБ РК — бесплатно.\n\n"
    "Как это работает: вы пополняете баланс, а после каждого запроса списывается только его стоимость — "
    "без абонентской платы. Баланс и история — в «👤 Кабинет».\n\n"
    "Выберите действие кнопкой внизу или просто пришлите документ для перевода. Подробнее — «❓ Помощь»."
)


async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    ctx.user_data.setdefault("mode", "translate")
    name = update.effective_user.first_name or ""
    await update.effective_message.reply_text(WELCOME.format(name=name).replace(", !", "!") + SUPPORT_LINE,
                                              reply_markup=MENU)
    if not billing.can_pay(update.effective_user):
        await show_cabinet(update, "Чтобы начать работу, пополните баланс 👇")


async def cmd_help(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text(HELP + SUPPORT_LINE, reply_markup=HELP_KB or MENU)


async def cmd_cabinet(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    await show_cabinet(update)


# ================================================================ админ: пополнение и статистика

ADMIN_HELP = (
    "Команды владельца:\n"
    "/add ID сумма [комментарий] — пополнить баланс (сумма в тенге; минус — списать)\n"
    "/user ID — баланс и последние операции клиента (можно @username)\n"
    "/users — список клиентов с балансами\n"
    "/stats [дней] — расход на Claude, выручка и прибыль (по умолчанию 30 дней)\n"
    "/report [дней или дата] — отчёт по клиентам: кто что делал и сколько потратил (каждый день приходит сам)\n"
    "/block ID [причина] — заблокировать пользователя навсегда, /unblock ID — разблокировать, /blocked — список"
)


async def admin_only(update: Update) -> bool:
    if billing.is_admin(update.effective_user.id):
        return True
    await update.effective_message.reply_text("Команда доступна только владельцу бота.")
    return False


async def cmd_add(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not await admin_only(update):
        return
    if len(ctx.args) < 2:
        return await update.effective_message.reply_text("Формат: /add ID сумма [комментарий]\nНапример: /add 123456789 5000 наличные\n\n" + ADMIN_HELP)
    row = billing.find_user(ctx.args[0])
    if row is None and ctx.args[0].lstrip("-").isdigit():
        uid = int(ctx.args[0])  # клиент ещё не заходил в бот — баланс всё равно зачислим
    elif row is None:
        return await update.effective_message.reply_text("Клиент не найден. Укажите числовой ID (клиент видит его в кабинете).")
    else:
        uid = row["id"]
    try:
        amount = float(ctx.args[1].replace(",", ".").replace("₸", ""))
    except ValueError:
        return await update.effective_message.reply_text("Сумма должна быть числом, например 5000.")
    note = " ".join(ctx.args[2:])
    bal = billing.topup(uid, amount, note)
    who = f"{row['name'] or ''} @{row['username']}".strip() if row else str(uid)
    await update.effective_message.reply_text(
        f"✅ {'Пополнено' if amount >= 0 else 'Списано'} {billing.money(abs(amount))} — {who} (ID {uid}).\n"
        f"Баланс: {billing.money(bal)}")
    if amount > 0:
        try:
            await ctx.bot.send_message(uid, f"💰 Баланс пополнен на {billing.money(amount)}. "
                                            f"Сейчас на балансе: {billing.money(bal)}. Можно работать!",
                                       reply_markup=MENU)
        except Exception:  # noqa: BLE001 — клиент ещё не запускал бота
            await update.effective_message.reply_text("(Клиенту не удалось отправить уведомление — он ещё не запускал бота.)")


def _target_id(arg: str) -> int | None:
    row = billing.find_user(arg)
    if row is not None:
        return row["id"]
    return int(arg) if arg.lstrip("-").isdigit() else None


async def cmd_block(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not await admin_only(update):
        return
    uid = _target_id(ctx.args[0]) if ctx.args else None
    if uid is None:
        return await update.effective_message.reply_text("Формат: /block ID [причина] (ID или @username)")
    if billing.is_admin(uid):
        return await update.effective_message.reply_text("Администратора заблокировать нельзя.")
    security.block(uid, " ".join(ctx.args[1:]))
    log.warning("Blocked by admin: %s", uid)
    await update.effective_message.reply_text(f"⛔ Пользователь {uid} заблокирован. Бот не будет ему отвечать. "
                                              f"Разблокировать: /unblock {uid}")


async def cmd_unblock(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not await admin_only(update):
        return
    uid = _target_id(ctx.args[0]) if ctx.args else None
    if uid is None:
        return await update.effective_message.reply_text("Формат: /unblock ID")
    security.unblock(uid)
    await update.effective_message.reply_text(f"✅ Пользователь {uid} разблокирован (снят и временный автоблок).")


async def cmd_blocked(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not await admin_only(update):
        return
    rows = security.blocked_list()
    if not rows:
        return await update.effective_message.reply_text("Заблокированных нет.")
    lines = [f"{uid} — с {datetime.fromtimestamp(ts):%d.%m.%Y}" + (f" ({note})" if note else "") for uid, ts, note in rows]
    await send_long(ctx.bot, update.effective_chat.id, "⛔ Заблокированы:\n" + "\n".join(lines))


async def cmd_user(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not await admin_only(update):
        return
    if not ctx.args:
        return await update.effective_message.reply_text("Формат: /user ID или /user @username")
    row = billing.find_user(ctx.args[0])
    if row is None:
        return await update.effective_message.reply_text("Клиент не найден.")
    lines = [f"👤 {row['name'] or '—'} @{row['username'] or '—'} (ID {row['id']})",
             f"Баланс: {billing.money(row['balance'])}", ""]
    for r in billing.history(row["id"], 15):
        when = datetime.fromtimestamp(r["ts"]).strftime("%d.%m %H:%M")
        cost = f"  (себест. ${r['cost_usd']:.3f})" if r["cost_usd"] else ""
        lines.append(f"{when}  {r['amount']:+,.0f} ₸  {r['action'] or ''} {r['note'] or ''}{cost}".replace(",", " "))
    await update.effective_message.reply_text("\n".join(lines)[:4000])


async def cmd_users(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not await admin_only(update):
        return
    rows = billing.users_list()
    if not rows:
        return await update.effective_message.reply_text("Клиентов пока нет.")
    lines = ["Клиенты (последние активные):", ""]
    for r in rows:
        tag = " ♾" if billing.is_free(r["id"]) else ""
        lines.append(f"{r['id']}  @{r['username'] or '—'}  {r['name'] or ''}{tag}\n"
                     f"   баланс {billing.money(r['balance'])}, потратил {billing.money(r['spent'])}")
    await update.effective_message.reply_text("\n".join(lines)[:4000])


async def cmd_stats(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not await admin_only(update):
        return
    days = int(ctx.args[0]) if ctx.args and ctx.args[0].isdigit() else 30
    st = billing.stats(days)
    rows = st["by_action"]
    if not rows:
        return await update.effective_message.reply_text(f"За {days} дн. запросов к Claude не было.")
    tot_cost = sum(r["cost"] or 0 for r in rows)
    tot_kzt = sum(r["cost_kzt"] or 0 for r in rows)
    tot_rev = sum(r["revenue"] or 0 for r in rows)
    lines = [f"📊 За {days} дн.", ""]
    for r in rows:
        avg = (r["cost"] or 0) / r["n"]
        lines.append(f"• {r['action']}: {r['n']} шт., себест. ${r['cost'] or 0:.2f} "
                     f"(в среднем ${avg:.3f} ≈ {billing.money((r['cost_kzt'] or 0) / r['n'])}), "
                     f"выручка {billing.money(r['revenue'] or 0)}")
    lines += ["",
              f"Расход на Claude: ${tot_cost:.2f} ≈ {billing.money(tot_kzt)}",
              f"Списано с клиентов: {billing.money(tot_rev)}",
              f"Пополнения: {billing.money(st['topups'])}",
              f"Прибыль с платных клиентов: {billing.money(tot_rev - sum(r['paid_cost_kzt'] or 0 for r in rows))}",
              f"Расход бесплатных пользователей и ошибок: "
              f"{billing.money(tot_kzt - sum(r['paid_cost_kzt'] or 0 for r in rows))}",
              "", "Курсы НБ РК в расход не входят — они бесплатные."]
    await update.effective_message.reply_text("\n".join(lines)[:4000])


async def cmd_lang(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if ctx.args and ctx.args[0].lower() in LANGS:
        ctx.user_data["lang"] = LANGS[ctx.args[0].lower()]
        return await update.effective_message.reply_text(f"Готово, перевожу на: {ctx.user_data['lang']}")
    opts = "\n".join(f"/lang {k} — {v}" for k, v in LANGS.items())
    await update.effective_message.reply_text(f"Выберите язык перевода:\n{opts}")


async def cmd_id(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text(f"Ваш Telegram ID: {update.effective_user.id}")


async def cleanup_memory(app: Application) -> None:
    """Раз в 10 минут убирает из памяти брошенные пакеты документов и неотправленные запросы."""
    while True:
        await asyncio.sleep(600)
        limit = datetime.now() - timedelta(minutes=STALE_MINUTES)
        freed = 0
        for ud in list(app.user_data.values()):
            for key, ts_key in (("pkg", "pkg_ts"), ("pending", "pending_ts")):
                if ud.get(key) and ud.get(ts_key, limit) <= limit:
                    ud.pop(key, None)
                    ud.pop(ts_key, None)
                    if key == "pkg":
                        ud.pop("pkg_msg", None)
                    freed += 1
            # перевод для кнопок «Подобрать коды» держим 2 часа
            if ud.get("last_translation") and ud.get("last_translation_ts", limit) <= limit - timedelta(minutes=90):
                ud.pop("last_translation", None)
                ud.pop("last_translation_ts", None)
                freed += 1
        security.cleanup()
        if freed:
            log.info("Cleanup: freed %s stale items", freed)


def build_report(since: datetime, until: datetime, title: str) -> str:
    """Отчёт владельцу: кто что делал, себестоимость, списано, прибыль, пополнения."""
    d = billing.report_rows(int(since.timestamp()), int(until.timestamp()))
    m = billing.money
    lines = [f"📊 {title}", ""]
    users: dict[int, dict] = {}
    for r in d["per_user"]:
        u = users.setdefault(r["user_id"], {"row": r, "acts": [], "cost": 0.0, "charged": 0.0, "n": 0, "failed": 0})
        u["acts"].append(f"{r['action']} ×{r['n']}")
        u["cost"] += r["cost_kzt"] or 0
        u["charged"] += r["charged"] or 0
        u["n"] += r["n"]
        u["failed"] += r["failed"] or 0
    if not users:
        lines.append("Запросов к Claude не было.")
    tot_cost = tot_charged = paid_cost = 0.0
    tot_n = 0
    for uid, u in sorted(users.items(), key=lambda x: -x[1]["cost"]):
        r = u["row"]
        who = f"@{r['username']}" if r["username"] else (r["name"] or str(uid))
        free = billing.is_free(uid)
        tag = " (бесплатно)" if free else ""
        lines.append(f"👤 {who}{tag}, ID {uid}")
        lines.append(f"   {', '.join(u['acts'])}")
        line = f"   себестоимость {m(u['cost'])}"
        if not free:
            line += f", списано {m(u['charged'])}, прибыль {m(u['charged'] - u['cost'])}, баланс {m(r['balance'] or 0)}"
            paid_cost += u["cost"]
        if u["failed"]:
            line += f", ошибок: {u['failed']}"
        lines.append(line)
        tot_cost += u["cost"]
        tot_charged += u["charged"]
        tot_n += u["n"]
    lines += ["", "Итого:",
              f"• запросов к Claude: {tot_n}",
              f"• расход на Claude: {m(tot_cost)}",
              f"• списано с клиентов: {m(tot_charged)}",
              f"• прибыль с клиентов: {m(tot_charged - paid_cost)}"]
    if d["topups"]:
        lines.append("• пополнения: " + ", ".join(
            f"{('@' + t['username']) if t['username'] else (t['name'] or t['user_id'])} {m(t['s'])}" for t in d["topups"]))
    if d["new_users"]:
        lines.append(f"• новых пользователей: {d['new_users']}")
    if d["low"]:
        lines += ["", "⚠️ Закончился баланс: " + ", ".join(
            f"{('@' + r['username']) if r['username'] else (r['name'] or r['id'])} ({m(r['balance'])})" for r in d["low"])]
    return "\n".join(lines)


async def send_long(bot_, chat_id: int, text: str) -> None:
    for k in range(0, len(text), 4000):
        await bot_.send_message(chat_id, text[k:k + 4000])


async def daily_report(app: Application) -> None:
    """Каждый день в REPORT_TIME присылает владельцам отчёт за сегодня."""
    try:
        hh, mm = (int(x) for x in REPORT_TIME.split(":"))
    except ValueError:
        log.warning("REPORT_TIME «%s» не похоже на ЧЧ:ММ — ежедневный отчёт выключен", REPORT_TIME)
        return
    while True:
        now = datetime.now(TZ)
        nxt = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if nxt <= now:
            nxt += timedelta(days=1)
        await asyncio.sleep((nxt - now).total_seconds())
        start = nxt.replace(hour=0, minute=0)
        text = build_report(start, nxt, f"Отчёт за {nxt:%d.%m.%Y} (до {nxt:%H:%M})")
        for admin in billing.ADMINS:
            try:
                await send_long(app.bot, admin, text)
            except Exception as e:  # noqa: BLE001
                log.warning("Report to %s failed: %s", admin, e)


async def cmd_report(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """/report — сегодня, /report 7 — последние 7 дней, /report 05.12.2026 — за день."""
    if not await admin_only(update):
        return
    now = datetime.now(TZ) + timedelta(seconds=1)  # включая запросы этой секунды
    arg = ctx.args[0] if ctx.args else ""
    if arg.isdigit() and int(arg) < 400:
        since = (now - timedelta(days=int(arg) - 1)).replace(hour=0, minute=0, second=0, microsecond=0)
        until, title = now, f"Отчёт за {arg} дн. ({since:%d.%m}–{now:%d.%m.%Y})"
    elif arg:
        d = nbk_rates.parse_date(arg)
        if not d:
            return await update.effective_message.reply_text("Формат: /report, /report 7 или /report 05.12.2026")
        since = datetime(d.year, d.month, d.day, tzinfo=TZ)
        until, title = since + timedelta(days=1), f"Отчёт за {d:%d.%m.%Y}"
    else:
        since = now.replace(hour=0, minute=0, second=0, microsecond=0)
        until, title = now, f"Отчёт за сегодня, {now:%d.%m.%Y} (до {now:%H:%M})"
    await send_long(ctx.bot, update.effective_chat.id, build_report(since, until, title))


async def post_init(app: Application) -> None:
    # фоновые задачи: обычные asyncio-задачи, ссылки храним, при остановке бота отменяем
    tasks = [asyncio.create_task(cleanup_memory(app))]
    if REPORT_TIME and billing.ADMINS:
        tasks.append(asyncio.create_task(daily_report(app)))
    app.bot_data["bg_tasks"] = tasks
    log.info("Background tasks: memory cleanup%s", f", daily report at {REPORT_TIME}" if len(tasks) > 1 else "")


async def post_stop(app: Application) -> None:
    for t in app.bot_data.get("bg_tasks", []):
        t.cancel()


def main() -> None:
    billing.init_db()
    security.init_blocklist(billing.DB_PATH)
    app = Application.builder().token(BOT_TOKEN).concurrent_updates(True).post_init(post_init).post_stop(post_stop).build()
    app.add_handler(TypeHandler(Update, gate), group=-1)  # антифлуд и блок-лист — раньше всех обработчиков
    app.add_handler(CommandHandler(["start", "menu"], cmd_start))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("lang", cmd_lang))
    app.add_handler(CommandHandler("id", cmd_id))
    app.add_handler(CommandHandler(["kurs", "rates"], cmd_kurs))
    app.add_handler(CommandHandler(["cabinet", "balance", "kabinet"], cmd_cabinet))
    app.add_handler(CommandHandler("add", cmd_add))
    app.add_handler(CommandHandler("user", cmd_user))
    app.add_handler(CommandHandler("users", cmd_users))
    app.add_handler(CommandHandler("stats", cmd_stats))
    app.add_handler(CommandHandler("report", cmd_report))
    app.add_handler(CommandHandler("block", cmd_block))
    app.add_handler(CommandHandler("unblock", cmd_unblock))
    app.add_handler(CommandHandler("blocked", cmd_blocked))
    app.add_handler(CallbackQueryHandler(on_cabinet_btn, pattern=r"^cab:(pay|hist)$"))
    app.add_handler(CallbackQueryHandler(on_rates_btn, pattern=r"^rates:(prev|all)$"))
    app.add_handler(CallbackQueryHandler(on_format, pattern=r"^fmt:"))
    app.add_handler(CallbackQueryHandler(on_pkg, pattern=r"^pkg:(go|clear)$"))
    app.add_handler(CallbackQueryHandler(on_decl, pattern=r"^decl:(tnved|g31)$"))
    app.add_handler(MessageHandler(filters.PHOTO | filters.Document.ALL, on_file))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    log.info("Bot started. Free users: %s, admins: %s", billing.FREE_USERS or "—", billing.ADMINS or "—")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
