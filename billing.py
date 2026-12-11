"""Баланс клиентов в тенге и учёт расходов на Claude API.

Как это работает:
  • у каждого пользователя есть баланс в тенге (SQLite, файл DB_PATH);
  • владелец пополняет баланс командой /add после оплаты наличными;
  • каждый запрос к Claude записывает реальные токены из ответа API;
  • после успешной задачи с клиента списывается себестоимость × MARKUP
    по официальному курсу доллара НБ РК на сегодня;
  • если баланс меньше MIN_BALANCE_KZT, платные функции закрыты и бот
    показывает личный кабинет с инструкцией по оплате.

Пользователи из ALLOWED_USERS и ADMIN_IDS пользуются ботом бесплатно,
но их расход тоже записывается (видно в /stats).
"""

import contextvars
import logging
import os
import sqlite3
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import date

import nbk_rates

log = logging.getLogger("customs-bot")


def _ids(name: str) -> set[int]:
    return {int(x) for x in os.environ.get(name, "").replace(" ", "").split(",") if x.strip().lstrip("-").isdigit()}


FREE_USERS = _ids("ALLOWED_USERS")             # пользуются бесплатно (владелец, сотрудники)
ADMINS = _ids("ADMIN_IDS") or set(FREE_USERS)  # могут пополнять балансы; по умолчанию = ALLOWED_USERS
FREE_USERS |= ADMINS

MARKUP = float(os.environ.get("MARKUP", "1.5"))                    # 1.5 = себестоимость + 50%
MIN_BALANCE = float(os.environ.get("MIN_BALANCE_KZT", "500"))      # меньше — платные функции закрыты
WELCOME_BONUS = float(os.environ.get("WELCOME_BONUS_KZT", "0"))    # подарок новому пользователю
USD_KZT_FALLBACK = float(os.environ.get("USD_KZT", "470"))         # если сайт НБ РК недоступен
_SUPPORT = os.environ.get("SUPPORT_USERNAME", "ytetemir").strip().lstrip("@")
PAY_INFO = (os.environ.get("PAY_INFO", "").strip()
            or (f"Для оплаты напишите в Telegram: @{_SUPPORT}" if _SUPPORT else "Напишите владельцу бота, чтобы оплатить."))
DB_PATH = os.environ.get("DB_PATH", "data/bot.db")

# Цены Claude API, $ за 1 млн токенов: вход, выход, запись в кэш (5 мин), чтение из кэша.
PRICES = {
    "claude-opus-5-5": (4.00, 20.00, 5.00, 0.20),
    "claude-sonnet-5-5": (2.00, 10.00, 2.50, 0.10),
    "claude-haiku-5-5": (0.10, 0.50, 0.125, 0.01),
}
# Haiku 5.5: если запрос длиннее 100 тыс. токенов, весь запрос по повышенной цене.
LONG_PRICES = {"claude-haiku-5-5": ((0.50, 2.50, 0.625, 0.05), 100_000)}
DEFAULT_PRICE = PRICES["claude-opus-5-5"]
WEB_SEARCH_USD = 10.00 / 1000  # $10 за 1000 поисков


# ================================================================ учёт одного запроса

@dataclass
class Bill:
    action: str
    cost_usd: float = 0.0
    tokens_in: int = 0
    tokens_out: int = 0
    cache_read: int = 0
    cache_write: int = 0
    searches: int = 0
    calls: int = 0
    models: set = field(default_factory=set)


_current: contextvars.ContextVar[Bill | None] = contextvars.ContextVar("bill", default=None)


def record(model: str, usage) -> None:
    """Вызывается после каждого ответа Claude: добавляет его стоимость к текущему запросу пользователя."""
    if usage is None:
        return
    p_in, p_out, p_cw, p_cr = PRICES.get(model, DEFAULT_PRICE)
    tin = usage.input_tokens or 0
    tout = usage.output_tokens or 0
    cw = usage.cache_creation_input_tokens or 0
    cr = usage.cache_read_input_tokens or 0
    if model in LONG_PRICES and tin + cw + cr > LONG_PRICES[model][1]:
        p_in, p_out, p_cw, p_cr = LONG_PRICES[model][0]
    st = getattr(usage, "server_tool_use", None)
    searches = (getattr(st, "web_search_requests", 0) or 0) if st else 0
    cost = (tin * p_in + tout * p_out + cw * p_cw + cr * p_cr) / 1_000_000 + searches * WEB_SEARCH_USD
    log.info("Claude %s: in=%s out=%s cache_w=%s cache_r=%s search=%s → $%.4f",
             model, tin, tout, cw, cr, searches, cost)
    bill = _current.get()
    if bill is None:
        return
    bill.cost_usd += cost
    bill.tokens_in += tin
    bill.tokens_out += tout
    bill.cache_write += cw
    bill.cache_read += cr
    bill.searches += searches
    bill.calls += 1
    bill.models.add(model)


# ================================================================ база

def _db() -> sqlite3.Connection:
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    return con


def init_db() -> None:
    with _db() as con:
        con.executescript("""
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY,
            username TEXT,
            name TEXT,
            balance REAL NOT NULL DEFAULT 0,
            created INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS tx (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            ts INTEGER NOT NULL,
            kind TEXT NOT NULL,          -- topup | charge | free | failed
            action TEXT,
            amount REAL NOT NULL,        -- тенге: + пополнение, − списание
            cost_usd REAL NOT NULL DEFAULT 0,
            usd_kzt REAL,
            tokens_in INTEGER DEFAULT 0,
            tokens_out INTEGER DEFAULT 0,
            cache_read INTEGER DEFAULT 0,
            cache_write INTEGER DEFAULT 0,
            searches INTEGER DEFAULT 0,
            note TEXT
        );
        CREATE INDEX IF NOT EXISTS tx_user ON tx(user_id, ts);
        """)


def touch_user(user) -> sqlite3.Row:
    """Создаёт пользователя при первом обращении, обновляет имя. Возвращает строку users."""
    name = " ".join(x for x in (user.first_name, user.last_name) if x)
    with _db() as con:
        row = con.execute("SELECT * FROM users WHERE id=?", (user.id,)).fetchone()
        if row is None:
            bonus = WELCOME_BONUS if user.id not in FREE_USERS else 0
            con.execute("INSERT INTO users(id, username, name, balance, created) VALUES (?,?,?,?,?)",
                        (user.id, user.username, name, bonus, int(time.time())))
            if bonus:
                con.execute("INSERT INTO tx(user_id, ts, kind, action, amount, note) VALUES (?,?,?,?,?,?)",
                            (user.id, int(time.time()), "topup", "Подарок", bonus, "приветственный бонус"))
        elif row["username"] != user.username or row["name"] != name:
            con.execute("UPDATE users SET username=?, name=? WHERE id=?", (user.username, name, user.id))
        return con.execute("SELECT * FROM users WHERE id=?", (user.id,)).fetchone()


def get_user(uid: int) -> sqlite3.Row | None:
    with _db() as con:
        return con.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()


def find_user(ref: str) -> sqlite3.Row | None:
    """По ID или @username."""
    ref = ref.strip()
    with _db() as con:
        if ref.lstrip("-").isdigit():
            return con.execute("SELECT * FROM users WHERE id=?", (int(ref),)).fetchone()
        return con.execute("SELECT * FROM users WHERE lower(username)=?", (ref.lstrip("@").lower(),)).fetchone()


def is_free(uid: int) -> bool:
    return uid in FREE_USERS


def is_admin(uid: int) -> bool:
    return uid in ADMINS


def can_pay(user) -> bool:
    row = touch_user(user)
    return is_free(user.id) or row["balance"] >= MIN_BALANCE


def topup(uid: int, amount: float, note: str = "") -> float:
    """Пополнение (или корректировка, если сумма отрицательная). Возвращает новый баланс."""
    with _db() as con:
        if con.execute("SELECT 1 FROM users WHERE id=?", (uid,)).fetchone() is None:
            con.execute("INSERT INTO users(id, balance, created) VALUES (?,?,?)", (uid, 0, int(time.time())))
        con.execute("UPDATE users SET balance = balance + ? WHERE id=?", (amount, uid))
        con.execute("INSERT INTO tx(user_id, ts, kind, action, amount, note) VALUES (?,?,?,?,?,?)",
                    (uid, int(time.time()), "topup", "Пополнение" if amount >= 0 else "Корректировка", amount, note))
        return con.execute("SELECT balance FROM users WHERE id=?", (uid,)).fetchone()["balance"]


def history(uid: int, limit: int = 10) -> list[sqlite3.Row]:
    with _db() as con:
        return con.execute("SELECT * FROM tx WHERE user_id=? ORDER BY id DESC LIMIT ?", (uid, limit)).fetchall()


def users_list(limit: int = 40) -> list[sqlite3.Row]:
    with _db() as con:
        return con.execute("""
            SELECT u.*, COALESCE(SUM(CASE WHEN t.kind='charge' THEN -t.amount END), 0) AS spent,
                   MAX(t.ts) AS last_ts
            FROM users u LEFT JOIN tx t ON t.user_id = u.id
            GROUP BY u.id ORDER BY last_ts DESC NULLS LAST LIMIT ?""", (limit,)).fetchall()


def stats(days: int) -> dict:
    since = int(time.time()) - days * 86400
    with _db() as con:
        by_action = con.execute("""
            SELECT action, COUNT(*) AS n, SUM(cost_usd) AS cost, SUM(cost_usd * usd_kzt) AS cost_kzt,
                   SUM(CASE WHEN kind='charge' THEN -amount ELSE 0 END) AS revenue,
                   SUM(CASE WHEN kind='charge' THEN cost_usd * usd_kzt ELSE 0 END) AS paid_cost_kzt,
                   SUM(tokens_in + cache_read + cache_write) AS tin, SUM(tokens_out) AS tout
            FROM tx WHERE ts>=? AND kind IN ('charge','free','failed')
            GROUP BY action ORDER BY cost DESC""", (since,)).fetchall()
        topups = con.execute("SELECT COALESCE(SUM(amount),0) AS s FROM tx WHERE ts>=? AND kind='topup' AND amount>0",
                             (since,)).fetchone()["s"]
    return {"by_action": by_action, "topups": topups}


def report_rows(since: int, until: int) -> dict:
    """Данные для отчёта владельцу за период [since, until): по клиентам и по типам запросов."""
    with _db() as con:
        per_user = con.execute("""
            SELECT t.user_id, u.username, u.name, u.balance, t.action,
                   COUNT(*) AS n, SUM(t.cost_usd * t.usd_kzt) AS cost_kzt,
                   SUM(CASE WHEN t.kind='charge' THEN -t.amount ELSE 0 END) AS charged,
                   SUM(CASE WHEN t.kind='failed' THEN 1 ELSE 0 END) AS failed
            FROM tx t LEFT JOIN users u ON u.id = t.user_id
            WHERE t.ts>=? AND t.ts<? AND t.kind IN ('charge','free','failed')
            GROUP BY t.user_id, t.action ORDER BY t.user_id""", (since, until)).fetchall()
        topups = con.execute("""
            SELECT t.user_id, u.username, u.name, SUM(t.amount) AS s FROM tx t LEFT JOIN users u ON u.id=t.user_id
            WHERE t.ts>=? AND t.ts<? AND t.kind='topup' GROUP BY t.user_id""", (since, until)).fetchall()
        new_users = con.execute("SELECT COUNT(*) AS n FROM users WHERE created>=? AND created<?",
                                (since, until)).fetchone()["n"]
        low = con.execute("""SELECT id, username, name, balance FROM users
                             WHERE balance < ? AND id IN (SELECT user_id FROM tx WHERE kind='charge')""",
                          (MIN_BALANCE,)).fetchall()
    return {"per_user": per_user, "topups": topups, "new_users": new_users,
            "low": [r for r in low if r["id"] not in FREE_USERS]}


# ================================================================ курс доллара

_rate_cache: dict[date, float] = {}


async def usd_kzt() -> float:
    today = date.today()
    if today in _rate_cache:
        return _rate_cache[today]
    try:
        _, rates = await nbk_rates.get_rates_latest(today)
        rate = rates["USD"]["per_unit"]
    except Exception as e:  # noqa: BLE001
        log.warning("USD rate fallback: %s", e)
        return USD_KZT_FALLBACK
    _rate_cache.clear()
    _rate_cache[today] = rate
    return rate


def money(x: float) -> str:
    return f"{x:,.0f} ₸".replace(",", " ")


# ================================================================ списание

@dataclass
class Charge:
    """Результат списания — для сообщения пользователю."""
    amount: float = 0.0       # сколько списано с клиента, ₸
    cost_kzt: float = 0.0     # себестоимость, ₸
    cost_usd: float = 0.0
    balance: float | None = None
    free: bool = False

    def text(self) -> str:
        if self.free:
            return (f"💡 Себестоимость запроса: ${self.cost_usd:.3f} ≈ {money(self.cost_kzt)} "
                    f"(клиенту было бы {money(self.cost_kzt * MARKUP)}).")
        return f"💳 Списано {money(self.amount)}. Остаток на балансе: {money(self.balance)}."


@asynccontextmanager
async def charge(user, action: str):
    """Оборачивает платную задачу. Собирает расход всех вызовов Claude внутри и списывает его после успеха.

    async with billing.charge(user, "Перевод") as ch:
        ...                       # вызовы claude_calls
    await send(ch.text())
    """
    touch_user(user)
    bill = Bill(action=action)
    token = _current.set(bill)
    ch = Charge(free=is_free(user.id))
    ok = False
    try:
        yield ch
        ok = True
    finally:
        _current.reset(token)
        if bill.calls:
            rate = await usd_kzt()
            ch.cost_usd = bill.cost_usd
            ch.cost_kzt = bill.cost_usd * rate
            if not ok:
                kind, amount = "failed", 0.0      # ошибка — клиент не платит, расход записываем
            elif ch.free:
                kind, amount = "free", 0.0
            else:
                kind, amount = "charge", round(ch.cost_kzt * MARKUP)
            ch.amount = amount
            with _db() as con:
                con.execute("UPDATE users SET balance = balance - ? WHERE id=?", (amount, user.id))
                con.execute("""INSERT INTO tx(user_id, ts, kind, action, amount, cost_usd, usd_kzt, tokens_in,
                               tokens_out, cache_read, cache_write, searches, note) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                            (user.id, int(time.time()), kind, action, -amount, bill.cost_usd, rate, bill.tokens_in,
                             bill.tokens_out, bill.cache_read, bill.cache_write, bill.searches,
                             ",".join(sorted(bill.models))))
                ch.balance = con.execute("SELECT balance FROM users WHERE id=?", (user.id,)).fetchone()["balance"]
            log.info("Billing %s user=%s action=%s cost=$%.4f charged=%s ₸", kind, user.id, action, bill.cost_usd, amount)
