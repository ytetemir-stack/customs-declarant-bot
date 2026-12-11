"""Расчёт таможенных платежей и пересчёт стоимости в тенге по курсу НБ РК.

Ставки и параметры даёт Claude (с проверкой по справочникам), а арифметику делает этот модуль,
чтобы в суммах не было ошибок округления и вычислений."""

import re
from datetime import date

import nbk_rates


def _rate(rates: dict, cur: str) -> float:
    cur = (cur or "").strip().upper()
    if cur in ("KZT", "ТЕНГЕ", "₸", ""):
        return 1.0
    if cur not in rates:
        raise ValueError(f"Нет курса НБ РК для валюты «{cur}».")
    return rates[cur]["per_unit"]


def _r2(x: float) -> float:
    return round(x + 1e-9, 2)


async def compute_payments(params: dict) -> dict:
    d = nbk_rates.parse_date(params.get("calc_date") or "") or date.today()
    rate_date, rates = await nbk_rates.get_rates_latest(d)

    rows, totals = [], {"tv": 0.0, "duty": 0.0, "excise": 0.0, "vat": 0.0}
    for it in params["items"]:
        cur = (it.get("currency") or "").upper()
        k = _rate(rates, cur)
        tv = it["value"] * k

        adv = tv * it["duty_adv_pct"] / 100 if it["duty_adv_pct"] > 0 else 0.0
        spec = 0.0
        if it["duty_spec_amount"] > 0 and it["qty"] > 0:
            spec = it["qty"] * it["duty_spec_amount"] * _rate(rates, it["duty_spec_currency"] or "EUR")
        rule = it["duty_rule"]
        if rule == "беспошлинно":
            duty = 0.0
        elif rule == "адвалорная":
            duty = adv
        elif rule == "специфическая":
            duty = spec
        elif rule == "комбинированная: большая из":
            duty = max(adv, spec)
        else:
            duty = adv + spec

        excise = 0.0
        if it["excise_pct"] > 0:
            excise += (tv + duty) * it["excise_pct"] / 100
        if it["excise_specific_kzt"] > 0 and it["qty"] > 0:
            excise += it["qty"] * it["excise_specific_kzt"]

        vat = (tv + duty + excise) * it["vat_pct"] / 100
        row = {**it, "rate": k, "tv_kzt": _r2(tv), "duty_kzt": _r2(duty), "duty_adv_kzt": _r2(adv),
               "duty_spec_kzt": _r2(spec), "excise_kzt": _r2(excise), "vat_kzt": _r2(vat),
               "total_kzt": _r2(duty + excise + vat)}
        rows.append(row)
        totals["tv"] += tv
        totals["duty"] += duty
        totals["excise"] += excise
        totals["vat"] += vat

    fee = float(params.get("fee_kzt") or 0)
    totals = {k: _r2(v) for k, v in totals.items()}
    totals["fee"] = _r2(fee)
    totals["all"] = _r2(totals["duty"] + totals["excise"] + totals["vat"] + fee)
    used = sorted({r["currency"].upper() for r in rows if r["currency"].upper() != "KZT"} |
                  {(r["duty_spec_currency"] or "EUR").upper() for r in rows if r["duty_spec_amount"] > 0})
    return {
        "rate_date": rate_date, "requested_date": d,
        "rates": {c: rates[c] for c in used if c in rates},
        "rows": rows, "totals": totals,
        "fee_basis": params.get("fee_basis", ""), "fee_confirmed": params.get("fee_confirmed", False),
        "assumptions": params.get("assumptions", ""),
    }


def money(x: float) -> str:
    return f"{x:,.2f}".replace(",", " ") + " ₸"


def payments_message(res: dict) -> str:
    t = res["totals"]
    lines = [f"🧮 Расчёт таможенных платежей (курс НБ РК на {res['rate_date']:%d.%m.%Y})"]
    if res["rate_date"] != res["requested_date"]:
        lines.append(f"⚠️ На {res['requested_date']:%d.%m.%Y} курс ещё не установлен — взят последний доступный.")
    lines.append("Курсы: " + ", ".join(f"1 {c} = {r['per_unit']:.4f} ₸" for c, r in res["rates"].items()))
    lines.append("")
    for n, r in enumerate(res["rows"], 1):
        warn = "" if r["duty_confirmed"] else " ⚠️ставка не подтверждена"
        lines.append(f"{n}) {r['name']} — {r['tnved_code']}")
        val = f"{r['value']:,.2f}".replace(",", " ")
        lines.append(f"   Тамож. стоимость: {val} {r['currency']} = {money(r['tv_kzt'])}")
        lines.append(f"   Пошлина ({r['duty_source'][:60]}): {money(r['duty_kzt'])}{warn}")
        if r["excise_kzt"]:
            lines.append(f"   Акциз: {money(r['excise_kzt'])}")
        lines.append(f"   НДС {r['vat_pct']:g}%: {money(r['vat_kzt'])}")
    lines += ["", f"Итого пошлина: {money(t['duty'])}"]
    if t["excise"]:
        lines.append(f"Итого акциз: {money(t['excise'])}")
    lines.append(f"Итого НДС: {money(t['vat'])}")
    lines.append(f"Таможенный сбор: {money(t['fee'])}" + ("" if res["fee_confirmed"] else " ⚠️не подтверждён"))
    lines.append(f"💰 ВСЕГО К УПЛАТЕ: {money(t['all'])}")
    return "\n".join(lines)


def _num(s: str) -> float | None:
    s = re.sub(r"[\s ]", "", str(s or "")).replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return None


async def enrich_dtfill(data: dict) -> dict:
    """Добавляет к данным ДТ курс (гр. 23) и стоимость в тенге по инвойсу (ориентир для гр. 45)."""
    rate_date, rates = await nbk_rates.get_rates_latest()
    curs = {it["g42_currency"].upper() for it in data["items"] if it.get("g42_currency")}
    for it in data["items"]:
        price, cur = _num(it.get("g42")), (it.get("g42_currency") or "").upper()
        try:
            it["g45_hint"] = _r2(price * _rate(rates, cur)) if price is not None and cur else None
        except ValueError:
            it["g45_hint"] = None
    rate_txt = "; ".join(f"{c}: {rates[c]['value']:g} за {rates[c]['quant']:g}" for c in sorted(curs) if c in rates)
    data["header"].append({
        "graph": "23", "name": "Курс валюты",
        "value": rate_txt or "—",
        "source": f"НБ РК на {rate_date:%d.%m.%Y}. Проверьте курс на дату регистрации ДТ",
    })
    data["rate_date"] = rate_date
    return data
