"""Клиент API «Продвижение» WB. Только официальный API, токен категории «Продвижение».

Проверено на живом кабинете 04.12.2026 (python -m app.check): все методы ниже.
Запись проверена вручную 04.12.2026 с откатом: set_bids (ставка в копейках, WB сразу отдаёт её
в adverts), nq_set_minus (список задаётся целиком; get-minus для товара без минусов отдаёт запись
с пустым списком).
"""
import asyncio
import time

from typing import Optional

import httpx

BASE = "https://advert-api.wildberries.ru"

# имя -> (HTTP-метод, путь, минимальная пауза между запросами в секундах)
ENDPOINTS = {
    "count":     ("GET",   "/adv/v1/promotion/count",   0.25),
    "adverts":   ("GET",   "/api/advert/v2/adverts",    0.25),
    "fullstats": ("GET",   "/adv/v3/fullstats",         21.0),
    "min_bids":  ("POST",  "/api/advert/v1/bids/min",   3.5),
    "set_bids":  ("PATCH", "/api/advert/v1/bids",       0.25),
    # продажи: API «Статистика», 1 запрос в минуту на метод
    "st_orders": ("GET", "https://statistics-api.wildberries.ru/api/v1/supplier/orders", 61.0),
    "st_sales":  ("GET", "https://statistics-api.wildberries.ru/api/v1/supplier/sales",  61.0),
    # остатки на складах WB: API «Аналитика» (категория «Аналитика» в токене), 1 запрос в 20 с.
    # Старый GET statistics-api .../supplier/stocks WB отключил 23.06.2026.
    "st_stocks": ("POST", "https://seller-analytics-api.wildberries.ru/api/analytics/v1/stocks-report/wb-warehouses", 20.5),
    # воронка карточек (API «Аналитика», 3 запроса в минуту, проверено 08.12.2026): по товарам за период —
    # с остатками WB и склада продавца; по дням — до 20 товаров и не дальше 7 дней назад
    "funnel":      ("POST", "https://seller-analytics-api.wildberries.ru/api/analytics/v3/sales-funnel/products", 20.5),
    "funnel_hist": ("POST", "https://seller-analytics-api.wildberries.ru/api/analytics/v3/sales-funnel/products/history", 20.5),
    # детальный отчёт о реализации (новая версия, старая v5 отключена WB)
    "fin_detailed": ("POST", "https://finance-api.wildberries.ru/api/finance/v1/sales-reports/detailed", 61.0),
    # поисковые кластеры
    "nq_stats":     ("POST", "/adv/v0/normquery/stats",     6.5),
    "nq_get_minus": ("POST", "/adv/v0/normquery/get-minus", 0.5),
    "nq_set_minus": ("POST", "/adv/v0/normquery/set-minus", 0.5),
}


# методы с общим лимитом: ждём по группе, а не по методу
LIMIT_GROUP = {"st_stocks": "analytics", "funnel": "analytics", "funnel_hist": "analytics"}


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


def _rows(data) -> list[dict]:
    """Список строк из ответа: голый список или обёртка {"data": [...]}, {"data": {"items": [...]}}."""
    for _ in range(3):
        if isinstance(data, list):
            return data
        if not isinstance(data, dict):
            return []
        data = next((data[k] for k in ("data", "items", "stocks", "report") if k in data), None)
    return data if isinstance(data, list) else []


class WBClient:
    def __init__(self, token: str, seller_id: int):
        self._headers = {"Authorization": token}
        self._limiter = _limiters.setdefault(seller_id, _Limiter())

    async def _call(self, name: str, *, params=None, json=None):
        method, path, interval = ENDPOINTS[name]
        async with httpx.AsyncClient(base_url=BASE, headers=self._headers, timeout=30) as http:
            for attempt in range(4):
                await self._limiter.wait(LIMIT_GROUP.get(name, name), interval)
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

    async def stat_stocks(self, page: int = 250000, max_pages: int = 20) -> list[dict]:
        """Текущие остатки на складах WB, офсетная пагинация (до 250 000 строк за запрос).

        Проверено 04.12.2026: тело {"limit", "offset"}; строки «товар × размер × склад» с полями
        nmId, chrtId, quantity, inWayToClient, inWayFromClient, warehouseId, warehouseName, regionName.
        """
        out = []
        for i in range(max_pages):
            data = await self._call("st_stocks", json={"limit": page, "offset": i * page})
            rows = _rows(data)
            out += rows
            if len(rows) < page:
                break
        return out

    async def funnel_products(self, start: str, end: str, page: int = 1000, max_pages: int = 20) -> dict:
        """Воронка по всем товарам за период; ответ склеивается в один {"data": {"products": [...]}}."""
        products = []
        for i in range(max_pages):
            data = await self._call("funnel", json={"selectedPeriod": {"start": start, "end": end},
                                                    "limit": page, "offset": i * page}) or {}
            part = (data.get("data") or {}).get("products") or []
            products += part
            if len(part) < page:
                break
        return {"data": {"products": products}}

    async def funnel_history(self, nm_ids: list[int], start: str, end: str) -> list[dict]:
        out = []
        for part in _chunks(nm_ids, 20):
            out += await self._call("funnel_hist", json={"selectedPeriod": {"start": start, "end": end},
                                                         "nmIds": part, "aggregationLevel": "day"}) or []
        return out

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


# Категории токена: официальная проверка подключения GET /ping на домене каждой категории.
# 200 — доступ есть, 401/403 — нет. «Нужна» — без неё не работает часть сервиса.
SCOPES = {
    "promotion": ("Продвижение", "https://advert-api.wildberries.ru/ping", "реклама и ставки", True),
    "statistics": ("Статистика", "https://statistics-api.wildberries.ru/ping", "заказы, продажи, СПП", True),
    "analytics": ("Аналитика", "https://seller-analytics-api.wildberries.ru/ping", "воронка, остатки своего склада", True),
    "finance": ("Финансы", "https://finance-api.wildberries.ru/ping", "отчёт о реализации, прибыль", True),
    "content": ("Контент", "https://content-api.wildberries.ru/ping", "характеристики карточек для подбора конкурентов", False),
    "prices": ("Цены и скидки", "https://discounts-prices-api.wildberries.ru/ping", "видеть и менять цену", False),
    "feedbacks": ("Вопросы и отзывы", "https://feedbacks-api.wildberries.ru/ping", "ответы ИИ на отзывы и вопросы", False),
    "chat": ("Чат с покупателями", "https://buyer-chat-api.wildberries.ru/ping", "ответы ИИ в чатах", False),
    "marketplace": ("Маркетплейс", "https://marketplace-api.wildberries.ru/ping", "сборочные задания FBS, остатки своего склада", False),
    "supplies": ("Поставки", "https://supplies-api.wildberries.ru/ping", "поставки на склады WB, коэффициенты приёмки", False),
    "returns": ("Возвраты покупателями", "https://returns-api.wildberries.ru/ping", "заявки на возврат", False),
    "documents": ("Документы", "https://documents-api.wildberries.ru/ping", "акты и документы", False),
    "tariffs": ("Тарифы", "https://common-api.wildberries.ru/ping", "комиссии, логистика, хранение", False),
}


async def check_scopes(token: str) -> dict:
    """{ключ: True/False/None} — None, если WB не ответил (сеть, лимит)."""
    import asyncio

    async def one(url):
        try:
            async with httpx.AsyncClient(timeout=15) as http:
                r = await http.get(url, headers={"Authorization": token})
            return True if r.status_code == 200 else False if r.status_code in (401, 403) else None
        except httpx.HTTPError:
            return None
    keys = list(SCOPES)
    res = await asyncio.gather(*(one(SCOPES[k][1]) for k in keys))
    return dict(zip(keys, res))


async def card(token: str, nm_id: int) -> Optional[dict]:
    """Карточка своего товара (API «Контент»): название, предмет, характеристики, габариты. None — нет доступа."""
    async with httpx.AsyncClient(timeout=30) as http:
        r = await http.post("https://content-api.wildberries.ru/content/v2/get/cards/list", headers={"Authorization": token},
                            json={"settings": {"cursor": {"limit": 10}, "filter": {"textSearch": str(nm_id), "withPhoto": -1}}})
    if r.status_code != 200:
        return None
    for c in r.json().get("cards") or []:
        if c.get("nmID") == nm_id:
            return {"title": c.get("title"), "subject": c.get("subjectName"), "brand": c.get("brand"),
                    "description": (c.get("description") or "")[:800], "dimensions": c.get("dimensions"),
                    "characteristics": {x.get("name"): x.get("value") for x in c.get("characteristics") or []}}
    return None


class RateLimited(RuntimeError):
    pass


_blocked: dict[tuple, float] = {}  # (токен-хеш, группа) -> до какого времени WB запретил запросы
_last: dict[tuple, float] = {}
COMM_INTERVAL = 1.5  # с между запросами одной группы: лимиты «Вопросов и отзывов» и чатов жёсткие
seen: dict[str, dict] = {}  # последние заголовки лимита по группам — для диагностики


class CommClient:
    """Отзывы, вопросы, чаты. Ответ 429 — уважаем X-Ratelimit-Retry и не стучимся до этого времени."""
    FEED = "https://feedbacks-api.wildberries.ru"
    CHAT = "https://buyer-chat-api.wildberries.ru"

    def __init__(self, token: str):
        import hashlib
        self._token = token
        self._key = hashlib.sha256(token.encode()).hexdigest()[:16]

    async def _req(self, group: str, method: str, url: str, **kw):
        import asyncio, time
        k = (self._key, group)
        if _blocked.get(k, 0) > time.time():
            raise RateLimited(f"WB ограничил запросы ({group}) ещё на {int(_blocked[k] - time.time())} с")
        wait = _last.get(k, 0) + COMM_INTERVAL - time.time()
        if wait > 0:
            await asyncio.sleep(wait)
        async with httpx.AsyncClient(timeout=40) as http:
            r = await http.request(method, url, headers={"Authorization": self._token}, **kw)
        _last[k] = time.time()
        # WB сообщает остаток и время до обнуления — если запросов не осталось, ждём сами, не дожидаясь 429
        seen[group] = {h: r.headers.get(h) for h in ("x-ratelimit-limit", "x-ratelimit-remaining", "x-ratelimit-reset")}
        if r.status_code < 400 and r.headers.get("x-ratelimit-remaining") == "0":
            try:
                _blocked[k] = time.time() + float(r.headers.get("x-ratelimit-reset") or 0)
            except ValueError:
                pass
        if r.status_code == 429:
            retry = r.headers.get("x-ratelimit-retry") or r.headers.get("retry-after") or "60"
            try:
                sec = float(retry)
            except ValueError:
                sec = 60.0
            _blocked[k] = time.time() + max(sec, 5)
            raise RateLimited(f"WB ограничил запросы ({group}) на {int(sec)} с")
        if r.status_code >= 400:
            raise RuntimeError(f"WB {r.status_code}: {r.text[:300]}")
        return r.json() if r.content else {}

    async def feedbacks(self, answered: bool = False, take: int = 100, skip: int = 0) -> dict:
        return (await self._req("feedbacks", "GET", self.FEED + "/api/v1/feedbacks",
                                params={"isAnswered": str(answered).lower(), "take": take, "skip": skip, "order": "dateDesc"})).get("data") or {}

    async def questions(self, answered: bool = False, take: int = 100, skip: int = 0) -> dict:
        return (await self._req("feedbacks", "GET", self.FEED + "/api/v1/questions",
                                params={"isAnswered": str(answered).lower(), "take": take, "skip": skip, "order": "dateDesc"})).get("data") or {}

    async def answer_feedback(self, wb_id: str, text: str):
        return await self._req("feedbacks", "POST", self.FEED + "/api/v1/feedbacks/answer", json={"id": wb_id, "text": text})

    async def answer_question(self, wb_id: str, text: str):
        return await self._req("feedbacks", "PATCH", self.FEED + "/api/v1/questions",
                               json={"id": wb_id, "answer": {"text": text}, "state": "wbRu"})

    async def chats(self) -> list:
        return (await self._req("chat", "GET", self.CHAT + "/api/v1/seller/chats")).get("result") or []

    async def events(self, next_: Optional[int] = None) -> dict:
        return (await self._req("chat", "GET", self.CHAT + "/api/v1/seller/events",
                                params={"next": next_} if next_ else None)).get("result") or {}

    async def send_chat(self, reply_sign: str, text: str):
        return await self._req("chat", "POST", self.CHAT + "/api/v1/seller/message",
                               files={"replySign": (None, reply_sign), "message": (None, text)})
