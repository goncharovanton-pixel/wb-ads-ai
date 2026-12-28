"""Заказы и остатки Ozon: разбор ответов Seller API. Чистая логика, без сети и базы.

Методы: /v3/posting/fbo/list, /v4/posting/fbs/list (прежние v2 и v3 Ozon отключил 31.08.2026) и
/v4/product/info/stocks. Форма ответов взята из описаний и открытых примеров, на живом кабинете не сверена, поэтому
разбор строгий: непонятный ответ — ошибка формата, а не ноль заказов. Покупателей (имя, адрес, телефон) не читаем.

Заказ = товар × количество в отправлении. День — создание отправления по Москве (нет даты создания — начало
обработки). Сумма — цена продавца × количество, отменённые тоже входят и считаются отдельно, как у WB. Выкупов
здесь нет: даты доставки и возвратов в этих списках сервис не берёт."""
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

MSK = timezone(timedelta(hours=3))


class OzonFormatError(Exception):
    """Ответ Ozon не той формы, что мы ждём: импортировать нельзя."""


def body(data: Any) -> dict:
    """Содержимое ответа: поля лежат в корне, у части методов — внутри result."""
    if isinstance(data, dict) and isinstance(data.get("result"), dict):
        data = data["result"]
    if not isinstance(data, dict):
        raise OzonFormatError("ответ Ozon не похож на список")
    return data


def msk_day(value: Any) -> Optional[str]:
    """Время Ozon (UTC, «2026-12-01T21:30:00.123456789Z») -> сутки по Москве."""
    if not value:
        return None
    m = re.match(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.\d+)?(Z|[+-]\d\d:\d\d)$", str(value))
    if not m:
        raise OzonFormatError("непонятная дата отправления")
    try:
        t = datetime.fromisoformat(m[1] + ("+00:00" if m[2] == "Z" else m[2]))
    except ValueError as e:
        raise OzonFormatError("непонятная дата отправления") from e
    return None if t.year < 2000 else t.astimezone(MSK).date().isoformat()  # 0001-01-01 — «не задано»


def _money(product: dict) -> tuple[float, str]:
    """Цена за штуку и валюта: число, строка или объект {amount, currency}."""
    price, cur = product.get("price"), product.get("currency_code")
    if isinstance(price, dict):
        cur = price.get("currency") or price.get("currency_code") or cur
        price = price.get("amount")
    try:
        if price is None or isinstance(price, bool):
            raise ValueError
        value = float(price)
        if not 0 <= value < 1e9:
            raise ValueError
    except (TypeError, ValueError) as e:
        raise OzonFormatError("в отправлении нет цены товара") from e
    if not re.fullmatch(r"[A-Za-z]{3}", str(cur or "")):  # рубли не додумываем: чужая валюта исказила бы общий итог
        raise OzonFormatError("в отправлении не указана валюта цены")
    return value, str(cur).upper()


def _int(value: Any, what: str) -> int:
    try:
        if isinstance(value, bool):
            raise ValueError
        n = int(value)
    except (TypeError, ValueError) as e:
        raise OzonFormatError(f"в ответе Ozon нет поля: {what}") from e
    if n < 0:
        raise OzonFormatError(f"отрицательное значение: {what}")
    return n


def sales_days(fbo: list[dict], fbs: list[dict]) -> tuple[list[dict], set[str]]:
    """Отправления -> строки «товар × день» (как SaleDay) и встреченные валюты. Повтор номера не удваивает заказ."""
    postings: dict[str, tuple[dict, bool]] = {}
    for rows, own in ((fbo, False), (fbs, True)):
        for p in rows:
            number = p.get("posting_number") if isinstance(p, dict) else None
            if not number:
                raise OzonFormatError("у отправления нет номера")
            postings[str(number)] = (p, own)  # последняя версия отправления — самая свежая
    out: dict[tuple[int, str], dict] = {}
    currencies: set[str] = set()
    for p, own in postings.values():
        day, status, products = msk_day(p.get("created_at")) or msk_day(p.get("in_process_at")), p.get("status"), p.get("products")
        if day is None or not status or not isinstance(products, list):
            raise OzonFormatError("у отправления нет даты, статуса или товаров")
        for x in products:
            if not isinstance(x, dict):
                raise OzonFormatError("непонятный товар в отправлении")
            nm, qty, (price, cur) = _int(x.get("sku"), "sku"), _int(x.get("quantity"), "quantity"), _money(x)
            currencies.add(cur)
            r = out.setdefault((nm, day), {"nm_id": nm, "day": day, "article": None, "title": None, "orders_qty": 0, "orders_sum": 0.0,
                                           "cancels": 0, "fbs_qty": 0})
            r["article"] = str(x.get("offer_id") or "")[:200] or r["article"]
            r["title"] = str(x.get("name") or "")[:300] or r["title"]
            r["orders_qty"] += qty
            r["orders_sum"] = round(r["orders_sum"] + price * qty, 2)
            if own:
                r["fbs_qty"] += qty
            if str(status).lower() in ("cancelled", "canceled"):
                r["cancels"] += qty
    return list(out.values()), currencies


def stocks(items: list[dict], sku_by_offer: dict[str, int]) -> dict[int, dict]:
    """Остатки по SKU: доступно к продаже = на складе − в резерве. Товар без складов — ноль, если SKU известен по заказам."""
    out: dict[int, dict] = {}
    for it in items:
        if not isinstance(it, dict) or not isinstance(it.get("stocks") or [], list):
            raise OzonFormatError("непонятный список остатков")
        offer = str(it.get("offer_id") or "")[:200] or None
        rows = it.get("stocks") or []
        if not rows and offer in sku_by_offer:
            out.setdefault(sku_by_offer[offer], {"article": offer, "quantity": 0, "wb_quantity": 0, "mp_quantity": 0})
        for s in rows:
            sku = _int(s.get("sku") or it.get("sku"), "sku остатка")
            free = max(0, _int(s.get("present"), "present") - _int(s.get("reserved") or 0, "reserved"))
            r = out.setdefault(sku, {"article": offer, "quantity": 0, "wb_quantity": 0, "mp_quantity": 0})
            r["article"] = r["article"] or offer
            r["quantity"] += free
            r["wb_quantity" if str(s.get("type") or "").lower() == "fbo" else "mp_quantity"] += free
    return out
