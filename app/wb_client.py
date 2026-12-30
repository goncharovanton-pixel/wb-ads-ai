"""Клиент API «Продвижение» WB. Только официальный API, токен категории «Продвижение».

Проверено на живом кабинете 04.12.2026 (python -m app.check): все методы ниже.
Запись проверена вручную 04.12.2026 с откатом: set_bids (ставка в копейках, WB сразу отдаёт её
в adverts), nq_set_minus (список задаётся целиком; get-minus для товара без минусов отдаёт запись
с пустым списком).
"""
import asyncio
import logging
import time

from typing import Optional

import httpx

from .config import settings

log = logging.getLogger("wbads.wb")

BASE = "https://advert-api.wildberries.ru"
MAX_429_WAIT = 60  # с: дольше ждать в запросе не будем
_penalty: dict[tuple, float] = {}  # (хвост токена, группа) -> до какого времени WB запретил запросы
# (хвост токена, группа) -> раньше этого времени не спрашиваем сами: WB сказал «осталось 0» или метод редкий.
# Это не запрет WB, а наше расписание — поэтому WBWait, а не ошибка
_planned: dict[tuple, float] = {}
# (хвост токена, группа) -> сколько WB просил ждать в последнем 429, с: так узнаём настоящий лимит метода
_learned: dict[tuple, float] = {}
# методы, которые WB разрешает редко: после удачного запроса — не раньше чем через столько секунд.
# Список кампаний: X-Ratelimit-Limit 1, второй запрос в течение часа — запрет почти на час (12.2026)
MIN_GAP = {"adverts": 3600}
ADVERTS_BATCH = 50
# «Статистика» отдаёт «примерно 80 000 строк» за ответ. Страницу короче этого числа считаем последней (с запасом:
# лишний запрос стоит минуту ожидания), длиннее — обязательно спрашиваем следующую
STAT_FULL_PAGE = 60_000
STAT_MAX_PAGES = 20
FIN_PAGE = 100_000
limits_log = logging.getLogger("wbads.limits")  # журнал лимитов: пишется в logs/wb_limits.log (main)


def _store_path() -> str:
    """Запреты WB переживают перезапуск: файл рядом с базой (иначе после обновления сервис сразу
    стучится снова и WB продлевает запрет)."""
    import os
    url = settings.database_url
    base = url.split("///", 1)[1] if url.startswith("sqlite") and "///" in url else "."
    return os.path.join(os.path.dirname(base) or ".", "wb_limits.json")


def _load_blocks():
    import json
    try:
        with open(_store_path()) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return
    t = time.time()
    for name, target in (("adv", _penalty), ("comm", None), ("plan", _planned)):
        for k, until in (data.get(name) or {}).items():
            if until > t:
                key = tuple(k.split("|", 1))
                (target if target is not None else _blocked_early)[key] = until
    for k, v in (data.get("learn") or {}).items():
        _learned[tuple(k.split("|", 1))] = v


def _save_blocks():
    import json
    t = time.time()
    data = {"adv": {"|".join(k): v for k, v in _penalty.items() if v > t},
            "comm": {"|".join(k): v for k, v in _blocked.items() if v > t},
            "plan": {"|".join(k): v for k, v in _planned.items() if v > t},
            "learn": {"|".join(k): v for k, v in _learned.items()}}
    try:
        tmp = _store_path() + ".tmp"
        with open(tmp, "w") as f:
            json.dump(data, f)
        import os
        os.replace(tmp, _store_path())
    except OSError as e:
        log.warning("не удалось сохранить запреты WB: %s", e)


_blocked_early: dict[tuple, float] = {}  # заполняется при загрузке до объявления _blocked ниже


def wait_left(token: str, group: str) -> float:
    """Сколько секунд до следующего разрешённого запроса группы: запрет WB или наше окно (0 — можно)."""
    k = (token[-16:], group)
    return max(0.0, _penalty.get(k, 0) - time.time(), _planned.get(k, 0) - time.time())


def block_left(token: str, group: str) -> float:
    """Сколько секунд ещё действует запрет WB для группы методов «Продвижения» (0 — запрета нет)."""
    return max(0.0, _penalty.get((token[-16:], group), 0) - time.time())

# имя -> (HTTP-метод, путь, минимальная пауза между запросами в секундах)
ENDPOINTS = {
    "count":     ("GET",   "/adv/v1/promotion/count",   0.25),
    # список кампаний: второй запрос сразу после первого WB наказывает запретом до часа (12.2026) — пауза минута
    "adverts":   ("GET",   "/api/advert/v2/adverts",    61.0),
    "fullstats": ("GET",   "/adv/v3/fullstats",         21.0),
    "min_bids":  ("POST",  "/api/advert/v1/bids/min",   3.5),
    "set_bids":  ("PATCH", "/api/advert/v1/bids",       0.25),
    # финансы рекламы (спецификация WB 08-promotion, 12.2026). Старый GET /adv/v1/budget убран (404),
    # остатки бюджетов теперь POST /api/advert/v2/budget, до 50 кампаний, 20 запросов в минуту
    "balance":   ("GET",   "/adv/v1/balance",           1.0),
    "budgets":   ("POST",  "/api/advert/v2/budget",     3.0),
    "deposit":   ("POST",  "/adv/v1/budget/deposit",    1.0),
    "start":     ("GET",   "/adv/v0/start",             0.25),
    "pause":     ("GET",   "/adv/v0/pause",             0.25),
    "save_ad":   ("POST",  "/adv/v2/seacat/save-ad",    1.0),   # создать кампанию (тип 9), до 50 товаров
    "auction_nms": ("PATCH", "/adv/v0/auction/nms",     1.0),   # добавить/убрать товары в кампании 4/9/11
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
    # новости и уведомления портала продавцов (API «Общее»), 1 запрос в минуту
    "news":        ("GET", "https://common-api.wildberries.ru/api/communications/v2/news", 61.0),
    "notices":     ("GET", "https://common-api.wildberries.ru/api/communications/v1/notifications", 61.0),
    # тарифы: короба (логистика и хранение по складам) — 60/мин, комиссии по категориям — 1/мин
    "tariff_box":  ("GET", "https://common-api.wildberries.ru/api/v1/tariffs/box", 1.0),
    "tariff_comm": ("GET", "https://common-api.wildberries.ru/api/v1/tariffs/commission", 61.0),
    # замеры габаритов (отчёты «Аналитики»): замеры склада и штрафы за занижение габаритов, 1/мин каждый
    "measure_wh":  ("GET", "https://seller-analytics-api.wildberries.ru/api/analytics/v1/warehouse-measurements", 61.0),
    "measure_pen": ("GET", "https://seller-analytics-api.wildberries.ru/api/analytics/v1/measurement-penalties", 61.0),
    # карточки товаров (API «Контент»): габариты упаковки, 100 запросов в минуту
    "cards":       ("POST", "https://content-api.wildberries.ru/content/v2/get/cards/list", 0.7),
    # оценки товаров (рейтинг, отзывы, скрыт ли из каталога) и отчёт «Поисковые запросы по вашим товарам»
    # (позиция, видимость, переходы из поиска; только с подпиской «Джем»). Оба — 3 запроса в минуту
    "item_rating": ("POST", "https://seller-analytics-api.wildberries.ru/api/analytics/v2/item-rating", 20.5),
    "search_items": ("POST", "https://seller-analytics-api.wildberries.ru/api/v2/search-report/table/details", 20.5),
    # черновики поставок FBW (категория «Поставки», персональный или сервисный токен), 30 запросов в минуту.
    # Склад и дату WB выбирают при планировании поставки в кабинете: в черновике их нет
    "drafts":       ("GET",    "https://supplies-api.wildberries.ru/api/supplies/v1/drafts", 2.1),
    "draft_create": ("POST",   "https://supplies-api.wildberries.ru/api/supplies/v1/drafts", 2.1),
    "draft_items":  ("GET",    "https://supplies-api.wildberries.ru/api/supplies/v1/drafts/{id}/items", 2.1),
    "draft_add":    ("POST",   "https://supplies-api.wildberries.ru/api/supplies/v1/drafts/{id}/items", 2.1),
    "draft_delete": ("DELETE", "https://supplies-api.wildberries.ru/api/supplies/v1/drafts/{id}", 2.1),
    # поисковые кластеры
    "nq_stats":     ("POST", "/adv/v0/normquery/stats",     6.5),
    "nq_get_minus": ("POST", "/adv/v0/normquery/get-minus", 0.5),
    "nq_set_minus": ("POST", "/adv/v0/normquery/set-minus", 0.5),
}


# методы с общим лимитом: ждём по группе, а не по методу
LIMIT_GROUP = {"st_orders": "statistics", "st_sales": "statistics","drafts": "drafts", "draft_create": "drafts", "draft_items": "drafts", "draft_add": "drafts",
               "draft_delete": "drafts",
               "st_stocks": "analytics", "funnel": "analytics", "funnel_hist": "analytics",
               "item_rating": "analytics", "search_items": "analytics"}


def _proxy():
    """Посредник для запросов к WB (WB_PROXY), если задан."""
    return settings.wb_proxy or None


class WBError(Exception):
    pass


class WBWait(WBError):
    """Окно WB для метода ещё не открылось — запрос не отправлялся. Это не сбой кабинета: работаем по
    сохранённым данным и спросим, когда окно откроется."""


class WBLimited(WBError):
    """WB ограничил частоту запросов. Про доступность самих данных это ничего не говорит."""


class WBIncomplete(WBError):
    """WB отдал не все страницы: импортировать такую выгрузку нельзя — недостающее выглядело бы нулём."""


class WBNetworkError(WBError):
    """Ответ WB не получен: запрос мог и пройти. Для записи (пополнение, ставка) исход неизвестен."""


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
        self.seller_id = seller_id

    async def _call(self, name: str, *, params=None, json=None, path_args: Optional[dict] = None):
        method, path, interval = ENDPOINTS[name]
        if path_args:
            path = path.format(**path_args)
        group = LIMIT_GROUP.get(name, name)
        key = (self._headers.get("Authorization", "")[-16:], group)
        # запрет мог быть записан под именем метода до объединения в группу (st_orders -> statistics)
        left = max(_penalty.get(key, 0), _penalty.get((key[0], name), 0)) - time.time()
        if left > 0:  # WB уже сказал ждать — не стучимся и не держим цикл (запрос раньше срока продлил бы запрет)
            raise WBLimited(f"{method} {path}: WB ограничил запросы ещё на {int(left)} с")
        planned = _planned.get(key, 0) - time.time()
        if planned > 0:
            raise WBWait(f"{method} {path}: следующий запрос по лимиту WB — через {int(planned // 60) + 1} мин")
        async with httpx.AsyncClient(base_url=BASE, headers=self._headers, timeout=30, proxy=_proxy()) as http:
            for attempt in range(4):
                await self._limiter.wait(group, interval)
                try:
                    resp = await http.request(method, path, params=params, json=json)
                except httpx.HTTPError as e:  # сеть: исход неизвестен — отдаём как ошибку WB, вызывающий решает
                    raise WBNetworkError(f"{method} {path}: сбой сети ({type(e).__name__}): {e}") from e
                if resp.status_code == 429 and attempt < 3:
                    hdr = {k: v for k, v in resp.headers.items() if k.lower().startswith("x-ratelimit") or k.lower() == "retry-after"}
                    log.warning("WB 429 %s: %s; %s", name, hdr, resp.text[:300])
                    limits_log.warning("429 кабинет=%s метод=%s группа=%s %s заголовки=%s",
                                       self.seller_id, name, group, method + " " + path.split("?")[0], hdr)
                    retry = resp.headers.get("X-Ratelimit-Retry")
                    try:
                        wait = float(retry) if retry else interval * 2 ** (attempt + 1)
                    except ValueError:
                        wait = interval * 2 ** (attempt + 1)
                    try:  # окно восстановления лимита — запоминаем, чтобы дальше не упираться
                        full = max(wait, float(resp.headers.get("X-Ratelimit-Reset") or 0))
                    except ValueError:
                        full = wait
                    if full > MAX_429_WAIT:
                        _learned[key] = full
                        _save_blocks()
                    if wait > MAX_429_WAIT:  # долгий запрет: запоминаем и выходим, а не спим под замком цикла
                        _penalty[key] = time.time() + wait
                        _save_blocks()
                        if wait >= 1800:
                            from . import notify
                            await notify.send(f"⏳ WB ограничил запросы {path} на {int(wait // 60)} мин — сервис подождёт и продолжит сам")
                        raise WBLimited(f"{method} {path}: WB ограничил запросы на {int(wait)} с")
                    await asyncio.sleep(wait)
                    continue
                if resp.status_code >= 400:
                    raise WBError(f"{method} {path} -> {resp.status_code}: {resp.text[:300]}")
                lim = {h: resp.headers.get(h) for h in ("X-Ratelimit-Limit", "X-Ratelimit-Remaining", "X-Ratelimit-Reset")}
                gap = MIN_GAP.get(group, 0)
                if lim["X-Ratelimit-Remaining"] is not None:
                    if lim["X-Ratelimit-Remaining"] in ("0", "1"):
                        log.info("лимит WB %s: %s", name, lim)
                    if lim["X-Ratelimit-Remaining"] == "0":  # запросы кончились — ждём обнуления сами, без 429
                        try:
                            reset = float(lim["X-Ratelimit-Reset"] or 0)
                        except ValueError:
                            reset = 0
                        # WB не сказал, когда восстановится, — ждём столько, сколько он просил в прошлый 429
                        reset = reset or _learned.get(key, 0)
                        limits_log.info("осталось 0 кабинет=%s метод=%s группа=%s ждём=%d с заголовки=%s",
                                        self.seller_id, name, group, reset, lim)
                        if reset > MAX_429_WAIT:
                            gap = max(gap, reset)
                        elif reset > 0:
                            self._limiter._next[group] = max(self._limiter._next.get(group, 0), time.monotonic() + reset)
                if gap:  # редкий метод или лимит исчерпан — следующий запрос не раньше окна, и после перезапуска тоже
                    _planned[key] = max(_planned.get(key, 0), time.time() + max(gap, _learned.get(key, 0) if group in MIN_GAP else 0))
                    _save_blocks()
                return resp.json() if resp.content else None
        raise WBLimited(f"{method} {path}: превышен лимит запросов")

    async def campaigns_count(self) -> dict:
        return await self._call("count") or {}

    async def adverts(self, ids: list[int]) -> list[dict]:
        """Кампании по ID — одним запросом, до 50. Метод WB разрешает примерно раз в час: вторая порция
        подряд получила бы запрет на час, поэтому порции выбирает вызывающий (runner.advert_batch)."""
        data = await self._call("adverts", params={"ids": ",".join(map(str, ids[:ADVERTS_BATCH]))}) or {}
        return data.get("adverts") or []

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

    # ---- бюджеты кампаний ----

    async def balance(self) -> dict:
        """{"balance": счёт, "net": баланс (взаиморасчёт из будущих продаж), "bonus": бонусы, "cashbacks": [...]}, ₽."""
        return await self._call("balance") or {}

    async def budgets(self, ids: list[int]) -> dict[int, float]:
        """Остаток бюджета кампаний в ₽ (только статусы 4, 9, 11)."""
        out = {}
        for part in _chunks(ids, 50):
            data = await self._call("budgets", json={"advertIds": part}) or {}
            for a in data.get("adverts") or []:
                out[int(a["advertId"])] = float(a.get("total") or 0)
        return out

    async def deposit(self, advert_id: int, rub: int, source: int) -> Optional[float]:
        """Пополняет бюджет кампании. source: 0 — счёт, 1 — баланс, 3 — бонусы. Минимум WB — 1000 ₽.
        Возвращает новый бюджет кампании."""
        data = await self._call("deposit", params={"id": advert_id},
                                json={"sum": int(rub), "type": int(source), "return": True}) or {}
        return float(data["total"]) if data.get("total") is not None else None

    async def pause(self, advert_id: int):
        """Поставить кампанию на паузу (статус 11)."""
        await self._call("pause", params={"id": advert_id})

    async def create_campaign(self, name: str, nm_ids: list[int], bid_type: str, payment_type: str,
                              placements: list[str]) -> int:
        """Новая кампания (статус 4 «готова к запуску», ставки — минимальные WB). placement_types — только для
        ручной ставки; для единой WB сам показывает и в поиске, и в рекомендациях."""
        body = {"name": name, "nms": [int(n) for n in nm_ids], "bid_type": bid_type, "payment_type": payment_type}
        if bid_type == "manual":
            body["placement_types"] = placements or ["search"]
        data = await self._call("save_ad", json=body)
        if isinstance(data, dict):
            data = data.get("id") or data.get("advertId") or data.get("advert_id")
        return int(data)

    async def campaign_products(self, advert_id: int, add: list[int] = (), delete: list[int] = ()) -> dict:
        """Добавить/убрать товары в кампании. Добавленным WB ставит текущую минимальную ставку."""
        data = await self._call("auction_nms", json={"nms": [{"advert_id": int(advert_id), "nms": {
            "add": [int(n) for n in add], "delete": [int(n) for n in delete]}}]})
        rows = data if isinstance(data, list) else (data or {}).get("nms") or []
        r = rows[0] if rows else {}
        nms = r.get("nms") or r
        return {"added": nms.get("added") or [], "deleted": nms.get("deleted") or []}

    async def start(self, advert_id: int):
        """Запуск кампании в статусе 4 (готова) или 11 (пауза)."""
        await self._call("start", params={"id": advert_id})

    # ---- новости, уведомления, тарифы, замеры ----

    async def news(self, date_from: str = "", from_id: int = 0) -> list[dict]:
        """Новости портала продавцов (до 100 за запрос): с даты YYYY-MM-DD или начиная с ID новости."""
        params = {"fromID": from_id} if from_id else {"from": date_from}
        return _rows(await self._call("news", params=params))

    async def notifications(self, limit: int = 100) -> list[dict]:
        """Уведомления кабинета, новые сверху. Только персональный или сервисный токен, только продавцы из РФ."""
        return _rows(await self._call("notices", params={"limit": limit, "timezone": "Europe/Moscow"}))

    async def tariffs_box(self, day: str) -> dict:
        """Тарифы для коробов на дату: {"dtNextBox", "dtTillMax", "warehouseList": [...]}."""
        data = await self._call("tariff_box", params={"date": day}) or {}
        return ((data.get("response") or {}).get("data")) or data.get("data") or {}

    async def commissions(self) -> list[dict]:
        """Комиссия WB по предметам и моделям продаж, %."""
        data = await self._call("tariff_comm", params={"locale": "ru"}) or {}
        return data.get("report") or []

    async def _report(self, name: str, date_from: str, date_to: str, page: int = 1000, max_pages: int = 10) -> list[dict]:
        out = []
        for i in range(max_pages):
            data = await self._call(name, params={"dateFrom": date_from, "dateTo": date_to,
                                                  "limit": page, "offset": i * page}) or {}
            part = (data.get("data") or {}).get("reports") or []
            out += part
            if len(part) < page:
                break
        return out

    async def warehouse_measurements(self, date_from: str, date_to: str) -> list[dict]:
        """Замеры габаритов товаров на складах WB (даты в RFC3339)."""
        return await self._report("measure_wh", date_from, date_to)

    async def measurement_penalties(self, date_from: str, date_to: str) -> list[dict]:
        """Удержания за занижение габаритов: замер склада против габаритов карточки, сумма штрафа."""
        return await self._report("measure_pen", date_from, date_to)

    async def cards_dimensions(self, max_pages: int = 50) -> dict[int, dict]:
        """Габариты упаковки (см) и штрихкоды из карточек (API «Контент»): {nmID: {length, width, height, subject, skus}}."""
        out, cursor = {}, {"limit": 100}
        for _ in range(max_pages):
            data = await self._call("cards", json={"settings": {"cursor": cursor, "filter": {"withPhoto": -1}}}) or {}
            cards = data.get("cards") or []
            for c in cards:
                d = c.get("dimensions") or {}
                ph = (c.get("photos") or [{}])[0]
                out[int(c["nmID"])] = {"length": d.get("length"), "width": d.get("width"), "height": d.get("height"),
                                       "subject": c.get("subjectName"), "vendor_code": c.get("vendorCode"),
                                       "title": c.get("title"), "photo": ph.get("tm") or ph.get("c246x328") or ph.get("big"),
                                       "skus": [{"sku": str(sku), "size": z.get("techSize") or z.get("wbSize") or ""}
                                                for z in c.get("sizes") or [] for sku in z.get("skus") or []]}
            cur = data.get("cursor") or {}
            if len(cards) < 100 or not cur.get("nmID"):
                break
            cursor = {"limit": 100, "updatedAt": cur.get("updatedAt"), "nmID": cur.get("nmID")}
        return out

    # ---- продажи и остатки (нужна категория «Статистика» в том же токене) ----

    async def _stat_pages(self, name: str, date_from: str, uid: str) -> list[dict]:
        """Все страницы «Статистики»: WB отдаёт до ~80 000 строк за раз, дальше — с lastChangeDate последней строки.
        Граничные строки приходят дважды, поэтому собираем по ключу uid (последняя версия строки побеждает)."""
        out: dict = {}
        cursor = date_from
        for _ in range(STAT_MAX_PAGES):
            page = await self._call(name, params={"dateFrom": cursor, "flag": 0}) or []
            for n, r in enumerate(page):
                out[r.get(uid) or f"без номера {len(out)} {n}"] = r
            if len(page) < STAT_FULL_PAGE:
                return list(out.values())
            last = max((str(r.get("lastChangeDate") or "") for r in page), default="")
            if not last or last <= cursor:
                raise WBIncomplete(f"{name}: WB повторяет ту же страницу (lastChangeDate {last or 'нет'}) — выгрузка неполная")
            cursor = last
        raise WBIncomplete(f"{name}: больше {STAT_MAX_PAGES} страниц — выгрузка неполная")

    async def stat_orders(self, date_from: str) -> list[dict]:
        return await self._stat_pages("st_orders", date_from, "srid")

    async def stat_sales(self, date_from: str) -> list[dict]:
        return await self._stat_pages("st_sales", date_from, "saleID")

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

    async def item_rating(self, start: str, end: str, page: int = 1000, max_pages: int = 10) -> list[dict]:
        """Оценки товаров за период: рейтинг карточки и по отзывам, перцентиль в предмете, число оценок, скрыт ли."""
        out = []
        for i in range(max_pages):
            data = await self._call("item_rating", json={"currentPeriod": {"start": start, "end": end},
                                                         "limit": page, "offset": i * page}) or {}
            part = (data.get("data") or {}).get("items") or []
            out += part
            if len(part) < page:
                break
        return out

    async def search_items(self, nm_ids: list[int], start: str, end: str, page: int = 1000) -> list[dict]:
        """Позиция, видимость и переходы из поиска по товарам за период (нужна подписка «Джем»)."""
        out = []
        for part in _chunks(nm_ids, page):
            data = await self._call("search_items", json={
                "currentPeriod": {"start": start, "end": end}, "nmIds": part, "positionCluster": "all",
                "orderBy": {"field": "avgPosition", "mode": "asc"}, "includeSubstitutedSKUs": True,
                "includeSearchTexts": True, "limit": page, "offset": 0}) or {}
            out += (data.get("data") or {}).get("products") or []
        return out

    # ---- черновики поставок (категория «Поставки») ----

    async def drafts(self, limit: int = 50) -> dict:
        return await self._call("drafts", params={"limit": limit, "offset": 0, "sort": "createdDt", "order": "desc"}) or {}

    async def draft_create(self) -> str:
        data = await self._call("draft_create") or {}
        if not data.get("draftId"):
            raise WBError(f"WB не вернул номер черновика: {str(data)[:200]}")
        return str(data["draftId"])

    async def draft_add(self, draft_id: str, items: list[dict]) -> list[dict]:
        """items: [{sku, quantity}]. Атомарно: при ошибке в любом штрихкоде WB не добавит ничего и вернёт ошибки."""
        data = await self._call("draft_add", path_args={"id": draft_id}, json={"items": items}) or {}
        return data.get("results") or []

    async def draft_items(self, draft_id: str) -> dict:
        return await self._call("draft_items", path_args={"id": draft_id}) or {}

    async def draft_delete(self, draft_id: str):
        await self._call("draft_delete", path_args={"id": draft_id})

    # ---- финансы (нужна категория «Финансы» в токене) ----

    async def finance_report(self, date_from: str, date_to: str, max_pages: int = 20) -> list[dict]:
        """Детальный отчёт о реализации за период. Постранично по rrdId, 1 запрос в минуту."""
        out, rrd_id = [], 0
        for _ in range(max_pages):
            page = await self._call("fin_detailed", json={
                "dateFrom": date_from, "dateTo": date_to, "limit": FIN_PAGE, "rrdId": rrd_id})
            if isinstance(page, dict):  # на случай обёртки {"data": [...]}
                page = page.get("data") or page.get("items") or []
            if not page:
                break
            out += page
            last = page[-1].get("rrdId", page[-1].get("rrd_id"))
            if len(page) < FIN_PAGE:
                break
            if last is None or last == rrd_id:
                raise WBIncomplete("финотчёт: WB повторяет ту же страницу — отчёт неполный")
            rrd_id = last
        else:
            raise WBIncomplete(f"финотчёт: больше {max_pages} страниц — отчёт неполный")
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
    "supplies": ("Поставки", "https://supplies-api.wildberries.ru/ping", "черновики поставок на склады WB", False),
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
            async with httpx.AsyncClient(timeout=15, proxy=_proxy()) as http:
                r = await http.get(url, headers={"Authorization": token})
            return True if r.status_code == 200 else False if r.status_code in (401, 403) else None
        except httpx.HTTPError:
            return None
    keys = list(SCOPES)
    res = await asyncio.gather(*(one(SCOPES[k][1]) for k in keys))
    return dict(zip(keys, res))


def _token_payload(token: str) -> dict:
    """Поля токена WB (JWT) без проверки подписи; {} — прочитать не получилось."""
    import base64
    import json as _json
    try:
        part = token.split(".")[1]
        data = _json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def token_sid(token: str) -> Optional[str]:
    """ID продавца из токена WB (поле sid). Подписи нет — годится только для токена, который уже принимал WB."""
    sid = _token_payload(token).get("sid")
    return sid if isinstance(sid, str) and sid else None


def token_expires(token: str):
    """Срок действия токена WB (JWT, поле exp) — datetime UTC или None, если не прочитать."""
    from datetime import datetime, timezone
    try:
        exp = _token_payload(token).get("exp")
        return datetime.fromtimestamp(int(exp), timezone.utc) if exp else None
    except Exception:
        return None


async def seller_info(token: str) -> Optional[dict]:
    """Название продавца из WB: {name — юрлицо/ИП, trade_mark — торговая марка, sid}. None — WB не ответил."""
    try:
        async with httpx.AsyncClient(timeout=15, proxy=_proxy()) as http:
            r = await http.get("https://common-api.wildberries.ru/api/v1/seller-info", headers={"Authorization": token})
        if r.status_code != 200:
            return None
        d = r.json() or {}
        return {"name": d.get("name"), "trade_mark": d.get("tradeMark") or d.get("trademark"), "sid": d.get("sid")}
    except (httpx.HTTPError, ValueError):
        return None


async def card(token: str, nm_id: int) -> Optional[dict]:
    """Карточка своего товара (API «Контент»): название, предмет, характеристики, габариты. None — нет доступа."""
    async with httpx.AsyncClient(timeout=30, proxy=_proxy()) as http:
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


_blocked: dict[tuple, float] = _blocked_early  # (токен-хеш, группа) -> до какого времени WB запретил запросы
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
        async with httpx.AsyncClient(timeout=40, proxy=_proxy()) as http:
            r = await http.request(method, url, headers={"Authorization": self._token}, **kw)
        _last[k] = time.time()
        # WB сообщает остаток и время до обнуления — если запросов не осталось, ждём сами, не дожидаясь 429
        seen[group] = {h: r.headers.get(h) for h in ("x-ratelimit-limit", "x-ratelimit-remaining", "x-ratelimit-reset")}
        if r.status_code < 400 and r.headers.get("x-ratelimit-remaining") == "0":
            try:
                _blocked[k] = time.time() + float(r.headers.get("x-ratelimit-reset") or 0)
                _save_blocks()
            except ValueError:
                pass
        if r.status_code == 429:
            retry = r.headers.get("x-ratelimit-retry") or r.headers.get("retry-after") or "60"
            try:
                sec = float(retry)
            except ValueError:
                sec = 60.0
            _blocked[k] = time.time() + max(sec, 5)
            _save_blocks()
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


_load_blocks()
