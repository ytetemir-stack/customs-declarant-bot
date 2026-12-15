"""Защита бота: антифлуд с автоблоком, блок-лист, одна задача Claude на человека,
общий лимит параллельных запросов к Claude и маскировка секретов в логах.

Всё настраивается через .env (значения по умолчанию подходят для небольшого бота):
  RATE_PER_MIN    — сколько сообщений/нажатий в минуту можно одному человеку (альбом считается за одно)
  AUTOBLOCK_MIN   — на сколько минут бот замолкает для флудера после 3 превышений за час
  AI_PARALLEL     — сколько запросов к Claude бот выполняет одновременно (остальные ждут в очереди)
"""

import asyncio
import logging
import os
import re
import sqlite3
import time
from contextlib import asynccontextmanager

RATE_PER_MIN = int(os.environ.get("RATE_PER_MIN", "30"))
AUTOBLOCK_MIN = int(os.environ.get("AUTOBLOCK_MIN", "60"))
AI_PARALLEL = max(1, int(os.environ.get("AI_PARALLEL", "3")))
STRIKES_TO_BLOCK = 3  # превышений лимита за час → временная блокировка


# ================================================================ секреты в логах

_SECRET_PATTERNS = [
    re.compile(r"\d{6,}:[A-Za-z0-9_-]{30,}"),    # токен Telegram-бота (в том числе внутри URL api.telegram.org/bot…)
    re.compile(r"sk-ant-[A-Za-z0-9_\-]{10,}"),   # ключ Claude API
    re.compile(r"EAA[A-Za-z0-9]{30,}"),           # токен Meta (WhatsApp Cloud API)
]


def redact(text: str) -> str:
    for name in ("TELEGRAM_BOT_TOKEN", "ANTHROPIC_API_KEY", "WA_TOKEN", "WA_APP_SECRET", "WA_VERIFY_TOKEN"):
        val = os.environ.get(name, "")
        if len(val) >= 8:
            text = text.replace(val, f"<{name}>")
    for p in _SECRET_PATTERNS:
        text = p.sub("<секрет скрыт>", text)
    return text


class RedactingFormatter(logging.Formatter):
    """Форматирует запись как обычно (вместе с трейсбеком) и вырезает из неё токены и ключи."""

    def format(self, record: logging.LogRecord) -> str:
        return redact(super().format(record))


def setup_logging(fmt: str, level: int = logging.INFO) -> None:
    logging.basicConfig(format=fmt, level=level)
    for h in logging.getLogger().handlers:
        h.setFormatter(RedactingFormatter(fmt))
    # httpx на уровне INFO пишет каждый URL запроса к Telegram, а в нём токен бота
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


# ================================================================ постоянный блок-лист (SQLite)

_blocked: set[int] = set()
_db_path = "data/bot.db"


def init_blocklist(db_path: str) -> None:
    """Создаёт таблицу blocked рядом с биллингом (таблицы биллинга не трогает) и загружает список."""
    global _db_path
    _db_path = db_path
    with sqlite3.connect(db_path) as con:
        con.execute("CREATE TABLE IF NOT EXISTS blocked (id INTEGER PRIMARY KEY, ts INTEGER NOT NULL, note TEXT)")
        _blocked.clear()
        _blocked.update(r[0] for r in con.execute("SELECT id FROM blocked"))


def is_blocked(uid: int) -> bool:
    return uid in _blocked


def blocked_in_db(uid: int) -> bool:
    """Проверка прямо по базе: для второго процесса (WhatsApp), чтобы /block из Telegram действовал сразу."""
    try:
        with sqlite3.connect(_db_path) as con:
            return con.execute("SELECT 1 FROM blocked WHERE id=?", (uid,)).fetchone() is not None
    except sqlite3.Error:
        return uid in _blocked


def block(uid: int, note: str = "") -> None:
    with sqlite3.connect(_db_path) as con:
        con.execute("INSERT OR REPLACE INTO blocked(id, ts, note) VALUES (?,?,?)", (uid, int(time.time()), note))
    _blocked.add(uid)


def unblock(uid: int) -> bool:
    with sqlite3.connect(_db_path) as con:
        con.execute("DELETE FROM blocked WHERE id=?", (uid,))
    was = uid in _blocked
    _blocked.discard(uid)
    _muted.pop(uid, None)
    _strikes.pop(uid, None)
    return was


def blocked_list() -> list[tuple[int, int, str]]:
    with sqlite3.connect(_db_path) as con:
        return list(con.execute("SELECT id, ts, note FROM blocked ORDER BY ts DESC"))


# ================================================================ антифлуд

_hits: dict[int, list[float]] = {}
_strikes: dict[int, list[float]] = {}
_muted: dict[int, float] = {}
_groups: dict[str, float] = {}  # media_group_id → когда видели (альбом считаем одним сообщением)


def rate_check(uid: int, media_group: str | None = None) -> str:
    """'ok' | 'slow' (предупредить один раз) | 'drop' (молча игнорировать) | 'block' (только что заблокирован)."""
    now = time.monotonic()
    if _muted.get(uid, 0) > now:
        return "drop"
    if media_group:
        key = f"{uid}:{media_group}"
        if key in _groups:
            return "ok"
        _groups[key] = now
    hits = [t for t in _hits.get(uid, []) if t > now - 60]
    hits.append(now)
    _hits[uid] = hits
    if len(hits) <= RATE_PER_MIN:
        return "ok"
    if len(hits) == RATE_PER_MIN + 1:
        strikes = [t for t in _strikes.get(uid, []) if t > now - 3600] + [now]
        _strikes[uid] = strikes
        if len(strikes) >= STRIKES_TO_BLOCK:
            _muted[uid] = now + AUTOBLOCK_MIN * 60
            return "block"
        return "slow"
    return "drop"


def cleanup() -> None:
    """Чистит старые записи антифлуда, чтобы память не росла."""
    now = time.monotonic()
    for d, age in ((_hits, 60), (_strikes, 3600)):
        for k in [k for k, v in d.items() if not v or v[-1] < now - age]:
            d.pop(k, None)
    for k in [k for k, t in _muted.items() if t < now]:
        _muted.pop(k, None)
    for k in [k for k, t in _groups.items() if t < now - 120]:
        _groups.pop(k, None)


# ================================================================ запросы к Claude

_busy: set[int] = set()
_sem: asyncio.Semaphore | None = None


def sem() -> asyncio.Semaphore:
    global _sem
    if _sem is None:
        _sem = asyncio.Semaphore(AI_PARALLEL)
    return _sem


def try_lock(uid: int) -> bool:
    """Занимает «слот» пользователя. False — у него уже идёт задача."""
    if uid in _busy:
        return False
    _busy.add(uid)
    return True


def release(uid: int) -> None:
    _busy.discard(uid)


def is_busy(uid: int) -> bool:
    return uid in _busy


@asynccontextmanager
async def ai_slot():
    async with sem():
        yield


def queue_full() -> bool:
    return sem().locked()
