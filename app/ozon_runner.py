"""Кабинеты Ozon: заказы и остатки — в те же таблицы, что у WB (SaleDay, Stock, Product), номер товара (nm_id) — SKU.
Поэтому главная, сводка и дефицит работают для Ozon без отдельных экранов. Только чтение.

Заказы: последние LIGHT_DAYS суток — каждый проход, вся история (HISTORY_DAYS) — окнами по WINDOW_DAYS от новых к
старым и раз в FULL_EVERY_H часов заново, чтобы догнать поздние отмены. Окно пишется целиком или не пишется вовсе;
место остановки хранится в AppSetting, после сбоя загрузка продолжается с него. Не загружаются: выкупы и возвраты,
финансовые начисления, расходы на рекламу.
"""
import asyncio
import json
import logging
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import delete, select

from . import coverage, ozon_orders
from .crypto import decrypt
from .models import AppSetting, Product, SaleDay, Seller, Stock
from .ozon_client import OzonError, OzonNetworkError, PerfAPI, SellerAPI
from .ozon_orders import OzonFormatError

log = logging.getLogger("wbads.ozon")
FBO, FBS = "/v3/posting/fbo/list", "/v4/posting/fbs/list"
LIGHT_DAYS = 14
WINDOW_DAYS = 30
HISTORY_DAYS = 180  # 90 дней и ещё 90 для сравнения
FULL_EVERY_H = 24
MARGIN_DAYS = 2     # запас к границам окна: фильтр Ozon и дата заказа могут разойтись на сутки
_locks: dict[int, asyncio.Lock] = {}  # своя очередь на кабинет: долгая первая загрузка Ozon не держит ставки WB


def seller_api(seller: Seller) -> SellerAPI:
    return SellerAPI(seller.ext_id, decrypt(seller.token_enc))


# Доказать, что аккаунт Performance принадлежит магазину, нечем: метода, связывающего его с продавцом, не найдено
# (docs/cabinet.md). Принятый ключ значит только «Ozon выдал по нему токен». Расходы по нему не загружаются.
PERF_UNCONFIRMED = "принадлежность рекламного аккаунта этому магазину не подтверждена"
PERF_LOCK = asyncio.Lock()  # проверка «аккаунт свободен» и сохранение — без гонки


async def perf_owner(session, client_id: str, own_id: int | None = None) -> Seller | None:
    """Другой кабинет, где уже сохранён этот Client ID рекламы: один аккаунт — не два магазина."""
    cid = client_id.strip().lower()
    for x in (await session.scalars(select(Seller).where(Seller.perf_enc.is_not(None)))).all():
        if x.id != own_id and json.loads(decrypt(x.perf_enc)).get("client_id", "").lower() == cid:
            return x
    return None


def scopes_of(seller: Seller) -> dict | None:
    """Сохранённые доступы. Без ключа рекламы у Ozon она «не подключена», что бы ни записала поздняя проверка."""
    sc = json.loads(seller.scopes) if seller.scopes else None
    if sc is not None and seller.platform == "ozon" and not seller.perf_enc:
        sc["performance"] = "none"
    return sc


def perf_api(seller: Seller):
    if not seller.perf_enc:
        return None
    d = json.loads(decrypt(seller.perf_enc))
    return PerfAPI(d["client_id"], d["client_secret"])


async def run_seller(session, seller: Seller) -> dict:
    """Проход по кабинету: ключ, свежие заказы, остатки, история. Сбой одной части не отменяет остальные и не
    стирает прежние данные. Возвращает {busy, rows, orders_error, stock_error}."""
    lock = _locks.setdefault(seller.id, asyncio.Lock())
    if lock.locked():
        return {"busy": True, "rows": 0, "orders_error": None, "stock_error": None}
    async with lock:
        return await _run(session, seller)


class _Gone(Exception):
    """Кабинет удалили, пока шла загрузка."""


async def _run(session, seller: Seller) -> dict:
    sid, ext, api, out = seller.id, seller.ext_id, seller_api(seller), {"busy": False, "rows": 0, "orders_error": None, "stock_error": None}

    async def step(source: str, title: str, fn):
        """Шаг загрузки -> (результат, ошибка). После сбоя сессия чистая, прежние данные на месте."""
        try:
            return await fn(), None
        except _Gone:
            raise
        except (OzonError, OzonFormatError) as e:
            err = str(e)
        except Exception as e:  # сбой базы или кода: не роняет плановый цикл
            log.exception("Ozon, %s, кабинет %s", source, sid)
            err = f"внутренняя ошибка: {type(e).__name__}"
        await session.rollback()
        await _alive(session, sid, ext)
        await coverage.mark_error(session, sid, source, f"{title}: {err}")
        await session.commit()
        return None, f"{title}: {err}"

    try:
        down = await _check(session, seller, api)
        if down:  # Ozon недоступен: остальные запросы только удлинят проход
            for source in ("sales", "stock"):
                await coverage.mark_error(session, sid, source, down)
            seller.last_error = down
            await session.commit()
            return {**out, "orders_error": down, "stock_error": down}
        today = _today()
        light = today - timedelta(days=LIGHT_DAYS - 1)
        before = (await coverage.states(session, sid)).get("sales") or {}
        age = coverage.age_hours(before.get("ok_at"))
        behind = age is not None and age > (LIGHT_DAYS - 1) * 24  # простой дольше свежего окна: между ним и историей дыра

        async def fresh():
            n = await _import(session, sid, ext, api, light, today)
            row = await _alive(session, sid, ext)
            row.last_sync = datetime.now(timezone.utc)
            row.scopes = json.dumps({**(json.loads(row.scopes) if row.scopes else {}), "seller": True})
            await coverage.mark_ok(session, sid, "sales")
            await session.commit()
            return n
        rows, out["orders_error"] = await step("sales", "Заказы Ozon", fresh)
        out["rows"] = rows or 0
        _, out["stock_error"] = await step("stock", "Остатки Ozon", lambda: _stocks(session, sid, ext, api))
        if out["orders_error"] is None:
            n, out["orders_error"] = await step("sales", "Заказы Ozon", lambda: _history(session, sid, ext, api, light, behind))
            out["rows"] += n or 0
        row = await _alive(session, sid, ext)
        row.last_error = (out["orders_error"] or out["stock_error"] or "")[:500] or None
        await session.commit()
    except _Gone:
        await session.rollback()
        log.info("кабинет Ozon %s удалён во время загрузки", sid)
    return out


def _today() -> date:
    from .runner import msk_now  # runner сам обращается к этому модулю
    return msk_now().date()


async def _alive(session, sid: int, ext: str) -> Seller:
    """Кабинет ещё существует и это он: SQLite отдаёт освободившийся номер следующему кабинету."""
    row = await session.scalar(select(Seller).where(Seller.id == sid).execution_options(populate_existing=True))
    if row is None or row.platform != "ozon" or row.ext_id != ext:
        raise _Gone
    return row


async def _check(session, seller: Seller, api: SellerAPI) -> str | None:
    """Доступы ключей. Возвращает причину, если Ozon сейчас не отвечает. Отказ рекламы на заказы не влияет, а отказ в
    списке товаров — ещё не отказ в заказах: у ключа могут быть только некоторые права, поэтому заказы пробуем всегда."""
    sc, down = json.loads(seller.scopes) if seller.scopes else {}, None
    try:
        await api.check()
        sc["seller"] = True
    except OzonError as e:
        if _refused(str(e)):
            sc["seller"] = False
        else:
            down = f"Проверка ключа: {e}"
    perf = perf_api(seller) if down is None else None
    if perf:
        try:
            await perf.check()
            sc["performance"] = True
        except OzonNetworkError:
            pass
        except OzonError as e:
            sc["performance"] = False if "не принят" in str(e) or _refused(str(e)) else sc.get("performance")
    seller.scopes, seller.checked_at = json.dumps(sc), datetime.now(timezone.utc)
    await session.commit()
    return down


def _refused(err: str) -> bool:
    return "Ozon 401" in err or "Ozon 403" in err


async def _import(session, sid: int, ext: str, api: SellerAPI, start: date, end: date) -> int:
    """Заказы за окно [start, end] целиком: обе схемы, все страницы, затем одна запись в базу."""
    msk = ozon_orders.MSK
    utc = lambda d, days: (datetime(d.year, d.month, d.day, tzinfo=msk) + timedelta(days=days)).astimezone(timezone.utc)  # noqa: E731
    fmt = "%Y-%m-%dT%H:%M:%SZ"
    since, to = utc(start, -MARGIN_DAYS).strftime(fmt), min(utc(end, 1 + MARGIN_DAYS), datetime.now(timezone.utc)).strftime(fmt)
    rows, currencies = ozon_orders.sales_days(await api.postings(FBO, since, to), await api.postings(FBS, since, to))
    a, b = start.isoformat(), end.isoformat()
    rows = [r for r in rows if a <= r["day"] <= b]
    seller = await _alive(session, sid, ext)
    if len(currencies) > 1:
        raise OzonFormatError("заказы в разных валютах (" + ", ".join(sorted(currencies)) + "): складывать их нельзя")
    if currencies:
        cur = currencies.pop()
        other = await session.scalar(select(SaleDay.id).where(SaleDay.seller_id == sid, (SaleDay.day < a) | (SaleDay.day > b)).limit(1))
        if seller.currency and seller.currency != cur and other is not None:
            raise OzonFormatError(f"валюта заказов сменилась с {seller.currency} на {cur}: складывать их нельзя")
        seller.currency = cur
    await session.execute(delete(SaleDay).where(SaleDay.seller_id == sid, SaleDay.day >= a, SaleDay.day <= b))
    for r in rows:
        session.add(SaleDay(seller_id=sid, **{k: v for k, v in r.items() if k != "title"}))
    await _products(session, sid, {r["nm_id"]: (r["article"], r["title"]) for r in rows})
    await coverage.mark_days(session, sid, "sales", coverage.day_range(a, b), _today().isoformat())
    await session.commit()
    return len(rows)


async def _products(session, sid: int, info: dict[int, tuple]) -> None:
    have = {p.nm_id: p for p in (await session.scalars(select(Product).where(Product.seller_id == sid))).all()}
    for nm, (article, title) in info.items():
        p = have.get(nm)
        if p is None:
            p = Product(seller_id=sid, nm_id=nm)
            session.add(p)
        p.vendor_code, p.title = article or p.vendor_code, title or p.title


async def _stocks(session, sid: int, ext: str, api: SellerAPI) -> int:
    items = await api.stocks()
    await _alive(session, sid, ext)
    known = {article: nm for nm, article in (await session.execute(
        select(SaleDay.nm_id, SaleDay.article).where(SaleDay.seller_id == sid, SaleDay.article.is_not(None)).distinct())).all()}
    rows = ozon_orders.stocks(items, known)
    await session.execute(delete(Stock).where(Stock.seller_id == sid))
    for nm, r in rows.items():
        session.add(Stock(seller_id=sid, nm_id=nm, in_way=0, **r))
    await _products(session, sid, {nm: (r["article"], None) for nm, r in rows.items()})
    await coverage.mark_ok(session, sid, "stock")
    await session.commit()
    return len(rows)


def history_key(sid: int) -> str:
    return f"ozon_orders:{sid}"


async def _history(session, sid: int, ext: str, api: SellerAPI, light: date, behind: bool) -> int:
    """Окна истории от новых к старым. {"to": день} — с какого дня вниз продолжать; None — всё загружено."""
    row = await session.get(AppSetting, history_key(sid))
    mark = json.loads(row.value) if row and row.value else {}
    done = datetime.fromisoformat(mark["done"]) if mark.get("done") else None
    if row is None:
        row = AppSetting(key=history_key(sid))
        session.add(row)
    t = datetime.now(timezone.utc)
    if not mark or behind or (mark.get("to") is None and (done is None or t - done >= timedelta(hours=FULL_EVERY_H))):
        mark = {"to": (light - timedelta(days=1)).isoformat()}
        row.value = json.dumps(mark)
        await session.commit()
    if mark.get("to") is None:
        return 0
    to, floor, n = date.fromisoformat(mark["to"]), _today() - timedelta(days=HISTORY_DAYS), 0
    while to >= floor:
        start = max(floor, to - timedelta(days=WINDOW_DAYS - 1))
        n += await _import(session, sid, ext, api, start, to)
        to = start - timedelta(days=1)
        row = await session.get(AppSetting, history_key(sid))
        row.value = json.dumps({"to": to.isoformat()})
        await session.commit()
    row.value = json.dumps({"to": None, "done": datetime.now(timezone.utc).isoformat()})
    await session.commit()
    return n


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
        "fbo": (FBO, {"filter": {"since": f"{ago}T00:00:00Z", "to": f"{today}T00:00:00Z"}, "limit": 5, "cursor": "", "sort_dir": "ASC"}),
        "fbs": (FBS, {"filter": {"since": f"{ago}T00:00:00Z", "to": f"{today}T00:00:00Z"}, "limit": 5, "cursor": "", "sort_dir": "ASC"}),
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
