"""Клиент API «Продвижение» WB. Только официальный API, токен категории «Продвижение».

ВАЖНО: пути, поля и лимиты ниже собраны из документации dev.wildberries.ru и заметок
о её обновлениях; на живом кабинете не проверялись. Перед первым запуском сверьте
таблицу ENDPOINTS и тела запросов с актуальной документацией.
"""
import asyncio
import time

import httpx

BASE = "https://advert-api.wildberries.ru"

# имя -> (HTTP-метод, путь, минимальная пауза между запросами в секундах)
ENDPOINTS = {
    "count":     ("GET",   "/adv/v1/promotion/count",   0.25),
    "adverts":   ("GET",   "/api/advert/v2/adverts",    0.25),
    "fullstats": ("GET",   "/adv/v3/fullstats",         21.0),
    "min_bids":  ("POST",  "/api/advert/v1/bids/min",   3.5),
    "set_bids":  ("PATCH", "/api/advert/v1/bids",       0.25),
    # продажи и остатки: API «Статистика», 1 запрос в минуту на метод
    "st_orders": ("GET", "https://statistics-api.wildberries.ru/api/v1/supplier/orders", 61.0),
    "st_sales":  ("GET", "https://statistics-api.wildberries.ru/api/v1/supplier/sales",  61.0),
    "st_stocks": ("GET", "https://statistics-api.wildberries.ru/api/v1/supplier/stocks", 61.0),
    # детальный отчёт о реализации (новая версия, старая v5 отключена WB)
    "fin_detailed": ("POST", "https://finance-api.wildberries.ru/api/finance/v1/sales-reports/detailed", 61.0),
    # поисковые кластеры
    "nq_stats":     ("POST", "/adv/v0/normquery/stats",     6.5),
    "nq_get_minus": ("POST", "/adv/v0/normquery/get-minus", 0.5),
    "nq_set_minus": ("POST", "/adv/v0/normquery/set-minus", 0.5),
}


class WBError(Exception):
    pass


class _Limiter:
    """Лимиты WB считаются на кабинет продавца, поэтому лимитер один на продавца."""

    def __init__(self):
        self._next: dict[str, float] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    async def wait(self, key: str, interval: float):
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            delay = self._next.get(key, 0.0) - time.monotonic()
            if delay > 0:
                await asyncio.sleep(delay)
            self._next[key] = time.monotonic() + interval


_limiters: dict[int, _Limiter] = {}


def _chunks(seq, n):
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


class WBClient:
    def __init__(self, token: str, seller_id: int):
        self._headers = {"Authorization": token}
        self._limiter = _limiters.setdefault(seller_id, _Limiter())

    async def _call(self, name: str, *, params=None, json=None):
        method, path, interval = ENDPOINTS[name]
        async with httpx.AsyncClient(base_url=BASE, headers=self._headers, timeout=30) as http:
            for attempt in range(4):
                await self._limiter.wait(name, interval)
                resp = await http.request(method, path, params=params, json=json)
                if resp.status_code == 429 and attempt < 3:
                    retry = resp.headers.get("X-Ratelimit-Retry")
                    await asyncio.sleep(float(retry) if retry else interval * 2 ** (attempt + 1))
                    continue
                if resp.status_code >= 400:
                    raise WBError(f"{method} {path} -> {resp.status_code}: {resp.text[:300]}")
                return resp.json() if resp.content else None
        raise WBError(f"{method} {path}: превышен лимит запросов")

    async def campaigns_count(self) -> dict:
        return await self._call("count") or {}

    async def adverts(self, ids: list[int]) -> list[dict]:
        out = []
        for part in _chunks(ids, 50):
            data = await self._call("adverts", params={"ids": ",".join(map(str, part))}) or {}
            out += data.get("adverts") or []
        return out

    async def fullstats(self, ids: list[int], begin: str, end: str) -> list[dict]:
        """Статистика за период (даты YYYY-MM-DD, не больше 31 дня)."""
        out = []
        for part in _chunks(ids, 50):
            data = await self._call("fullstats", params={
                "ids": ",".join(map(str, part)), "beginDate": begin, "endDate": end})
            out += data or []
        return out

    async def min_bids(self, advert_id: int, nm_ids: list[int], payment_type: str) -> dict:
        return await self._call("min_bids", json={
            "advert_id": advert_id, "nm_ids": nm_ids, "payment_type": payment_type,
            "placement_types": ["combined", "search", "recommendation"]}) or {}

    async def set_bid(self, advert_id: int, nm_id: int, placement: str, rub: float):
        """Меняет ставку одного товара в одной зоне. WB принимает ставки в копейках."""
        await self._call("set_bids", json={"bids": [{
            "advert_id": advert_id,
            "nm_bids": [{"nm_id": nm_id, "bid_kopecks": int(round(rub * 100)),
                         "placement": placement}]}]})

    # ---- продажи и остатки (нужна категория «Статистика» в том же токене) ----

    async def stat_orders(self, date_from: str) -> list[dict]:
        return await self._call("st_orders", params={"dateFrom": date_from, "flag": 0}) or []

    async def stat_sales(self, date_from: str) -> list[dict]:
        return await self._call("st_sales", params={"dateFrom": date_from, "flag": 0}) or []

    async def stat_stocks(self) -> list[dict]:
        return await self._call("st_stocks", params={"dateFrom": "2019-06-20"}) or []

    # ---- финансы (нужна категория «Финансы» в токене) ----

    async def finance_report(self, date_from: str, date_to: str, max_pages: int = 20) -> list[dict]:
        """Детальный отчёт о реализации за период. Постранично по rrdId, 1 запрос в минуту."""
        out, rrd_id = [], 0
        for _ in range(max_pages):
            page = await self._call("fin_detailed", json={
                "dateFrom": date_from, "dateTo": date_to, "limit": 100000, "rrdId": rrd_id})
            if isinstance(page, dict):  # на случай обёртки {"data": [...]}
                page = page.get("data") or page.get("items") or []
            if not page:
                break
            out += page
            last = page[-1].get("rrdId", page[-1].get("rrd_id"))
            if last is None or last == rrd_id:
                break
            rrd_id = last
        return out

    # ---- поисковые кластеры ----

    async def normquery_stats(self, items: list[dict], begin: str, end: str) -> list[dict]:
        """Статистика кластеров. items: [{"advert_id": .., "nm_id": ..}], даты YYYY-MM-DD."""
        out = []
        for part in _chunks(items, 100):
            data = await self._call("nq_stats", json={"from": begin, "to": end, "items": part})
            if data:
                out.append(data)
        return out

    async def get_minus(self, advert_id: int, nm_id: int) -> dict:
        return await self._call("nq_get_minus", json={
            "items": [{"advert_id": advert_id, "nm_id": nm_id}]}) or {}

    async def set_minus(self, advert_id: int, nm_id: int, norm_queries: list[str]):
        """ВНИМАНИЕ: метод задаёт список минус-фраз целиком. Фразы, которых нет в списке,
        WB из минусов убирает, поэтому сюда передаётся старый список плюс новые фразы."""
        await self._call("nq_set_minus", json={
            "advert_id": advert_id, "nm_id": nm_id, "norm_queries": norm_queries})
