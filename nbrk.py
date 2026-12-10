"""Официальные курсы Национального Банка Республики Казахстан (nationalbank.kz)."""

import re
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta

import httpx

URL = "https://nationalbank.kz/rss/get_rates.cfm?fdate={d}"
MAIN = ["USD", "EUR", "CNY", "JPY", "RUB"]
NAMES = {"USD": "Доллар США", "EUR": "Евро", "CNY": "Китайский юань", "JPY": "Японская иена", "RUB": "Российский рубль"}
FLAGS = {"USD": "🇺🇸", "EUR": "🇪🇺", "CNY": "🇨🇳", "JPY": "🇯🇵", "RUB": "🇷🇺"}

_cache: dict[str, dict] = {}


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


def parse_xml(text: str) -> dict:
    root = ET.fromstring(text)
    out = {}
    for it in root.iter("item"):
        code = (it.findtext("title") or "").strip().upper()
        try:
            value = float((it.findtext("description") or "").replace(",", "."))
            quant = float(it.findtext("quant") or 1) or 1
        except ValueError:
            continue
        change = (it.findtext("change") or "").strip()
        out[code] = {
            "name": (it.findtext("fullname") or code).strip().capitalize(),
            "value": value,          # тенге за quant единиц
            "quant": quant,
            "per_unit": value / quant,  # тенге за 1 единицу
            "change": change,
        }
    return out


async def get_rates(d: date) -> dict:
    """Курсы на дату. {} — если на эту дату курс ещё не установлен."""
    key = d.strftime("%d.%m.%Y")
    if key in _cache:
        return _cache[key]
    async with httpx.AsyncClient(timeout=20) as client:
        r = await client.get(URL.format(d=key))
        r.raise_for_status()
    rates = parse_xml(r.text)
    if rates and d <= date.today():
        _cache[key] = rates  # прошлые курсы не меняются
    return rates


async def get_rates_latest(d: date | None = None) -> tuple[date, dict]:
    """Курсы на дату, а если на неё ещё нет — на ближайшую предыдущую (до 7 дней назад)."""
    d = d or date.today()
    for back in range(8):
        cur = d - timedelta(days=back)
        rates = await get_rates(cur)
        if rates:
            return cur, rates
    raise RuntimeError("Нацбанк не вернул курсы. Попробуйте позже.")


def fmt_rate(code: str, r: dict) -> str:
    q = int(r["quant"]) if r["quant"].is_integer() else r["quant"]
    unit = f"{q} {code}" if q != 1 else f"1 {code}"
    ch = ""
    if r["change"] and r["change"] not in ("0", "0.00", "+0.00"):
        ch = f"  ({'▲' if r['change'].startswith('+') else '▼'} {r['change'].lstrip('+')})"
    return f"{FLAGS.get(code, '•')} {NAMES.get(code, r['name'])}: {unit} = {r['value']:.2f} ₸{ch}"


def rates_message(d: date, rates: dict, codes: list[str] | None = None) -> str:
    codes = codes or MAIN
    lines = [fmt_rate(c, rates[c]) for c in codes if c in rates]
    return f"💱 Официальные курсы НБ РК на {d:%d.%m.%Y}\n\n" + "\n".join(lines)


def find_codes(text: str, rates: dict) -> list[str]:
    """Коды валют, упомянутые в тексте (USD, EUR, ...)."""
    return [c for c in re.findall(r"\b[A-Za-z]{3}\b", text.upper()) if c in rates]
