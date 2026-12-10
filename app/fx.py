"""Курсы валют ЦБ РФ: деньги кабинетов других стран (например, WB Беларусь — расчёты в BYN) сервис
показывает в рублях по курсу ЦБ на день операции. Курсы кешируются в базе (fx_rates): ЦБ не дёргаем повторно.
"""
import logging
import xml.etree.ElementTree as ET
from datetime import date, timedelta
from typing import Optional

import httpx
from sqlalchemy import select

from .models import FxRate

log = logging.getLogger("wbads.fx")

# код ISO -> внутренний код валюты ЦБ (для XML_dynamic)
CBR_IDS = {"BYN": "R01090B", "KZT": "R01335", "UZS": "R01717", "KGS": "R01370", "AMD": "R01060"}
# как валюту пишет WB в отчёте (currency_name) -> ISO
NAMES = {"руб": "RUB", "rub": "RUB", "рос. руб": "RUB", "российский рубль": "RUB", "rur": "RUB",
         "byn": "BYN", "бел. руб": "BYN", "бел.руб": "BYN", "белорусский рубль": "BYN", "br": "BYN",
         "kzt": "KZT", "тенге": "KZT", "uzs": "UZS", "сум": "UZS", "kgs": "KGS", "сом": "KGS",
         "amd": "AMD", "драм": "AMD"}
SYMBOL = {"RUB": "₽", "BYN": "Br", "KZT": "₸", "UZS": "сум", "KGS": "сом", "AMD": "֏"}


def code(name) -> Optional[str]:
    """Название валюты из отчёта -> ISO-код; None — не распознано (считаем рублями и пишем в лог)."""
    if not name:
        return None
    s = str(name).strip().lower().rstrip(".")
    if s.upper() in CBR_IDS or s.upper() == "RUB":
        return s.upper()
    return NAMES.get(s) or NAMES.get(s.replace(" ", ""))


async def _fetch(cur: str, d1: date, d2: date) -> dict[str, float]:
    url = "https://www.cbr.ru/scripts/XML_dynamic.asp"
    params = {"date_req1": d1.strftime("%d/%m/%Y"), "date_req2": d2.strftime("%d/%m/%Y"), "VAL_NM_RQ": CBR_IDS[cur]}
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.get(url, params=params)
        r.raise_for_status()
    out = {}
    for rec in ET.fromstring(r.content).findall("Record"):
        dd, mm, yy = rec.get("Date").split(".")
        nominal = float(rec.findtext("Nominal").replace(",", "."))
        out[f"{yy}-{mm}-{dd}"] = float(rec.findtext("Value").replace(",", ".")) / nominal
    return out


async def rates(session, cur: str, d1: str, d2: str) -> dict[str, float]:
    """Курс «рублей за 1 единицу валюты» на каждый день d1..d2 (выходные — по последнему курсу ЦБ)."""
    if cur == "RUB":
        return {}
    if cur not in CBR_IDS:
        raise ValueError(f"Нет курса ЦБ для валюты {cur}")
    start, end = date.fromisoformat(d1) - timedelta(days=10), date.fromisoformat(d2)
    have = {r.day: r.rate for r in (await session.scalars(select(FxRate).where(
        FxRate.code == cur, FxRate.day >= start.isoformat(), FxRate.day <= end.isoformat()))).all()}
    today = date.today()
    # нужен запрос к ЦБ, если нет курса хотя бы на один рабочий день периода (ЦБ публикует курс накануне)
    need_fetch = any((start + timedelta(days=i)).isoformat() not in have
                     for i in range((end - start).days + 1)
                     if (start + timedelta(days=i)).weekday() < 5 and start + timedelta(days=i) <= today)
    if need_fetch:
        got = await _fetch(cur, start, min(end, date.today()))
        for day, rate in got.items():
            if day not in have:
                session.add(FxRate(code=cur, day=day, rate=rate))
            have[day] = rate
        await session.flush()
    out, last = {}, None
    for i in range((end - start).days + 1):
        day = (start + timedelta(days=i)).isoformat()
        last = have.get(day, last)
        if day >= d1:
            if last is None:
                raise ValueError(f"Нет курса ЦБ {cur} на {day}")
            out[day] = last
    return out
