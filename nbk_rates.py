"""Курсы НБ РК для бота: загрузка через пакет nbrk (PyPI), здесь — форматирование сообщений и разбор дат."""

import re
from datetime import date, datetime, timedelta

import nbrk

MAIN = ["USD", "EUR", "CNY", "JPY", "RUB"]
NAMES = {"USD": "Доллар США", "EUR": "Евро", "CNY": "Китайский юань", "JPY": "Японская иена", "RUB": "Российский рубль"}
FLAGS = {"USD": "🇺🇸", "EUR": "🇪🇺", "CNY": "🇨🇳", "JPY": "🇯🇵", "RUB": "🇷🇺"}


def parse_date(text: str) -> date | None:
    """«10.12.2026», «10.12.26», «10/12/2026», «2026-12-10», «вчера», «сегодня»."""
    t = (text or "").strip().lower()
    if not t or t == "сегодня":
        return date.today()
    if t == "вчера":
        return date.today() - timedelta(days=1)
    for fmt in ("%d.%m.%Y", "%d.%m.%y", "%d/%m/%Y", "%Y-%m-%d", "%d-%m-%Y"):
        try:
            return datetime.strptime(t, fmt).date()
        except ValueError:
            pass
    return None


def _as_dict(r: nbrk.Rates) -> dict:
    """Курсы пакета nbrk в формате, с которым работает бот (float)."""
    return {
        x.code: {
            "name": x.name,
            "value": float(x.value),  # тенге за quant единиц
            "quant": float(x.quant),
            "per_unit": float(x.per_unit),  # тенге за 1 единицу
            "change": f"{x.change:+}" if x.change else "0",
        }
        for x in r
    }


async def get_rates(d: date) -> dict:
    """Курсы на дату. {} — если на эту дату курс ещё не установлен."""
    return _as_dict(await nbrk.arates(d))


async def get_rates_latest(d: date | None = None) -> tuple[date, dict]:
    """Курсы на дату, а если на неё ещё нет — на ближайшую предыдущую (до 7 дней назад)."""
    try:
        r = await nbrk.alatest(d or date.today())
    except nbrk.NBRKError as e:
        raise RuntimeError("Нацбанк не вернул курсы. Попробуйте позже.") from e
    return r.date, _as_dict(r)


def fmt_rate(code: str, r: dict) -> str:
    q = int(r["quant"]) if r["quant"].is_integer() else r["quant"]
    unit = f"{q} {code}" if q != 1 else f"1 {code}"
    ch = ""
    if r["change"] and r["change"] not in ("0", "0.00", "+0.00"):
        ch = f"  ({'▲' if r['change'].startswith('+') else '▼'} {r['change'].lstrip('+-')})"
    return f"{FLAGS.get(code, '•')} {NAMES.get(code, r['name'])}: {unit} = {r['value']:.2f} ₸{ch}"


def rates_message(d: date, rates: dict, codes: list[str] | None = None) -> str:
    codes = codes or MAIN
    lines = [fmt_rate(c, rates[c]) for c in codes if c in rates]
    return f"💱 Официальные курсы НБ РК на {d:%d.%m.%Y}\n\n" + "\n".join(lines)


def find_codes(text: str, rates: dict) -> list[str]:
    """Коды валют, упомянутые в тексте (USD, EUR, ...)."""
    return [c for c in re.findall(r"\b[A-Za-z]{3}\b", text.upper()) if c in rates]
