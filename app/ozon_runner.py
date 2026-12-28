"""Кабинеты Ozon: загрузка данных в те же таблицы, что у WB (товары, продажи, остатки, финансы) — тогда
сводка, прибыль, себестоимость и юнит-экономика работают для Ozon без отдельных экранов. Номер товара
(nm_id) у Ozon — SKU.

Этап 1 (сейчас): подключение и проверка ключей. Загрузка данных пишется по живым ответам Ozon после
подключения первого кабинета (probe), реклама — этапом 2.
"""
import json
import logging
from datetime import date, datetime, timedelta, timezone

from .crypto import decrypt
from .models import Seller
from .ozon_client import OzonError, PerfAPI, SellerAPI

log = logging.getLogger("wbads.ozon")


def seller_api(seller: Seller) -> SellerAPI:
    return SellerAPI(seller.ext_id, decrypt(seller.token_enc))


def perf_api(seller: Seller):
    if not seller.perf_enc:
        return None
    d = json.loads(decrypt(seller.perf_enc))
    return PerfAPI(d["client_id"], d["client_secret"])


async def run_seller(session, seller: Seller):
    """Плановый проход по кабинету Ozon: пока — проверка доступа. last_sync не трогаем: ключ работает, но
    данные не загружались, и «обновлено только что» рядом с пустыми заказами читалось бы как ноль продаж."""
    try:
        await seller_api(seller).check()
        perf = perf_api(seller)
        if perf:
            await perf.check()
        seller.checked_at, seller.last_error = datetime.now(timezone.utc), None
    except OzonError as e:
        seller.last_error = str(e)[:500]
    await session.commit()


def _shape(x, depth=0):
    """Структура ответа без значений: ключи и типы (для сверки формы ответов Ozon)."""
    if depth > 5:
        return "…"
    if isinstance(x, dict):
        return {k: _shape(v, depth + 1) for k, v in list(x.items())[:60]}
    if isinstance(x, list):
        return [_shape(x[0], depth + 1), f"×{len(x)}"] if x else []
    return type(x).__name__


async def probe(seller: Seller) -> dict:
    """Пробные запросы на чтение к методам, нужным для загрузки, — форма ответов (без значений)."""
    api, out = seller_api(seller), {}
    today, ago = date.today(), date.today() - timedelta(days=7)
    calls = {
        "product_list": ("/v3/product/list", {"filter": {"visibility": "ALL"}, "limit": 5, "last_id": ""}),
        "stocks": ("/v4/product/info/stocks", {"filter": {"visibility": "ALL"}, "limit": 5, "cursor": ""}),
        "analytics": ("/v1/analytics/data", {"date_from": ago.isoformat(), "date_to": today.isoformat(),
                                              "metrics": ["revenue", "ordered_units"], "dimension": ["sku", "day"],
                                              "limit": 5, "offset": 0}),
        "fbo": ("/v2/posting/fbo/list", {"dir": "ASC", "filter": {"since": f"{ago}T00:00:00Z", "to": f"{today}T23:59:59Z"},
                                         "limit": 5, "offset": 0, "with": {"financial_data": True, "analytics_data": True}}),
        "fbs": ("/v3/posting/fbs/list", {"dir": "ASC", "filter": {"since": f"{ago}T00:00:00Z", "to": f"{today}T23:59:59Z"},
                                         "limit": 5, "offset": 0, "with": {"financial_data": True}}),
        "transactions": ("/v3/finance/transaction/list", {"filter": {"date": {"from": f"{ago}T00:00:00.000Z", "to": f"{today}T00:00:00.000Z"},
                                                                     "transaction_type": "all"}, "page": 1, "page_size": 5}),
        "accrual_by_day": ("/v1/finance/accrual/by-day", {"date_from": ago.isoformat(), "date_to": today.isoformat()}),
    }
    for name, (path, body) in calls.items():
        try:
            data = await api.call(path, body)
            out[name] = _shape(data)
        except OzonError as e:
            out[name] = f"ошибка: {e}"
    pl = out.get("product_list")
    try:
        ids = [i["product_id"] for i in ((await api.call("/v3/product/list", calls["product_list"][1])).get("result") or {}).get("items", [])]
        out["product_info"] = _shape(await api.call("/v3/product/info/list", {"product_id": ids[:3]})) if ids else "нет товаров"
    except OzonError as e:
        out["product_info"] = f"ошибка: {e}"
    perf = perf_api(seller)
    if perf:
        try:
            camps = await perf.call("/api/client/campaign")
            out["perf_campaigns"] = _shape(camps)
            lst = camps.get("list") or []
            if lst:
                cid = lst[0].get("id")
                for name, path in (("perf_products", f"/api/client/campaign/{cid}/v2/products"),
                                   ("perf_daily", "/api/client/statistics/daily/json")):
                    try:
                        params = {"campaignIds": cid, "dateFrom": ago.isoformat(), "dateTo": today.isoformat()} if "daily" in name else None
                        out[name] = _shape(await perf.call(path, params=params))
                    except OzonError as e:
                        out[name] = f"ошибка: {e}"
        except OzonError as e:
            out["perf_campaigns"] = f"ошибка: {e}"
    return out
