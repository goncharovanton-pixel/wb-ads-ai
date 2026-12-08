"""Снимок выдачи WB, присланный из браузера владельца (закладка «Отправить в WB Ads AI»). Чистая логика.

Сервер сайт WB не опрашивает: страницу открывает и отправляет сам владелец. Здесь — проверка и разбор
присланного: артикулы, текст карточки, цена на сайте (первая сумма в ₽ — текущая цена, вторая обычно
зачёркнутая старая), сравнение по цене за штуку. Решение «аналог или нет» и число штук в упаковке
определяет ИИ (advisor.match_competitors), считает — код.
"""
import re
from typing import Optional
from urllib.parse import quote

MAX_ITEMS = 300
MAX_TEXT = 600
_PRICE = re.compile(r"(\d{1,3}(?:[\s  ]\d{3})+|\d{2,7})(?:[.,]\d{1,2})?\s*₽")
WB_ORIGIN = re.compile(r"^https://([a-z0-9-]+\.)*wildberries\.ru$")


def clean_items(items: list) -> list[dict]:
    """Только {nm, text}: артикул 5–12 цифр, текст до MAX_TEXT, без повторов, не больше MAX_ITEMS."""
    out, seen = [], set()
    for x in items[:MAX_ITEMS * 2]:
        if not isinstance(x, dict):
            continue
        try:
            nm = int(x.get("nm"))
        except (TypeError, ValueError):
            continue
        if not 10_000 <= nm < 10 ** 12 or nm in seen:
            continue
        seen.add(nm)
        out.append({"nm": nm, "text": re.sub(r"\s+", " ", str(x.get("text") or ""))[:MAX_TEXT].strip()})
        if len(out) >= MAX_ITEMS:
            break
    return out


def site_price(text: str) -> Optional[float]:
    """Текущая цена на сайте — первая сумма в рублях в тексте карточки."""
    m = _PRICE.search(text or "")
    if not m:
        return None
    v = float(re.sub(r"[\s  ]", "", m.group(1)))
    return v if v >= 10 else None


def per_unit(price: Optional[float], qty: Optional[float]) -> Optional[float]:
    return round(price / qty, 2) if price and qty and qty > 0 else None


def equivalent(price: Optional[float], comp_qty: Optional[float], our_qty: Optional[float]) -> Optional[float]:
    """Цена конкурента, пересчитанная на наше количество в упаковке (200 шт против 100 шт — сравнимо)."""
    if not price:
        return None
    if comp_qty and our_qty and comp_qty > 0 and comp_qty != our_qty:
        return round(price / comp_qty * our_qty, 2)
    return price


def search_url(query: str) -> str:
    return "https://www.wildberries.ru/catalog/0/search.aspx?search=" + quote(query.strip())


def query_from_url(url: str) -> Optional[str]:
    from urllib.parse import parse_qs, urlparse
    try:
        q = parse_qs(urlparse(url).query).get("search")
    except ValueError:
        return None
    return q[0][:200] if q else None
