"""Продажи и остатки: сбор из API «Статистика» и сводка для пульта и менеджера."""
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, select

from . import coverage, dayspend, parsing, sales
from .crypto import decrypt
from .models import AppSetting, FunnelDay, Item, Product, RegionDay, SaleDay, Seller, Stock
from .runner import msk_now
from .wb_client import WBClient, WBError

HISTORY_DAYS = 90  # WB хранит заказы и выкупы 90 дней; что старше — копится в базе с первого подключения
FULL_EVERY_H = 6   # полная загрузка истории не чаще, остальное — последние дни (лимиты «Статистики» WB)
LIGHT_DAYS = 3
BUYOUT_MIN_ORDERS = 10
FUNNEL_DAYS = 7  # WB отдаёт воронку по дням не дальше 7 дней назад
log = logging.getLogger("sales")
_funnel_sync: dict[int, datetime] = {}


async def sync_sales(session, seller: Seller) -> int:
    """Тянет заказы, выкупы и остатки. Возвращает число строк «товар × день»."""
    client = WBClient(decrypt(seller.token_enc), seller.id)
    # Полная история (90 дней) — раз в FULL_EVERY_H часов, в остальные циклы — последние LIGHT_DAYS дней.
    # WB отдаёт строки, изменённые с dateFrom: все заказы и выкупы, созданные с этой даты, в ответе есть,
    # поэтому дни с dateFrom пересобираются целиком. Отмена старого заказа догонит при полной загрузке.
    mark_key = f"sales_full:{seller.id}"
    mark = await session.get(AppSetting, mark_key)
    full = mark is None or not mark.value or (
        datetime.now(timezone.utc) - datetime.fromisoformat(mark.value) >= timedelta(hours=FULL_EVERY_H))
    msk_today = msk_now().date()
    date_from = (msk_today - timedelta(days=HISTORY_DAYS if full else LIGHT_DAYS)).isoformat()
    orders = await client.stat_orders(date_from)
    rows = parsing.sales_days(orders, await client.stat_sales(date_from))
    rows = [r for r in rows if r["day"] >= date_from]
    regions = [r for r in parsing.region_days(orders) if r["day"] >= date_from]
    try:  # остатки — другой API (нужна категория «Аналитика»); без них продажи всё равно сохраняем
        stock = parsing.stocks(await client.stat_stocks())
    except WBError:
        stock = None
    try:  # воронка за 7 дней: остатки и на складах WB, и на своём складе (FBS)
        today = msk_today
        funnel = parsing.funnel_products(await client.funnel_products(
            (today - timedelta(days=FUNNEL_DAYS - 1)).isoformat(), today.isoformat()))
    except WBError as e:
        log.warning("воронка: %s", e)
        funnel = None
    if funnel:
        stock = merge_stocks(stock or {}, funnel)

    await session.execute(delete(SaleDay).where(SaleDay.seller_id == seller.id, SaleDay.day >= date_from))
    for r in rows:
        session.add(SaleDay(seller_id=seller.id, **r))
    await session.execute(delete(RegionDay).where(RegionDay.seller_id == seller.id, RegionDay.day >= date_from))
    for r in regions:
        session.add(RegionDay(seller_id=seller.id, **r))
    if funnel:  # снимок дня для факторов продаж: остатки WB и своего склада, локализация, рейтинг
        from . import factors_runner
        await factors_runner.save_funnel(session, seller.id, funnel)
    if stock is not None:  # при ошибке оставляем прошлые остатки, а не стираем их
        await session.execute(delete(Stock).where(Stock.seller_id == seller.id))
        for nm_id, s in stock.items():
            session.add(Stock(seller_id=seller.id, nm_id=nm_id, **s))
        await coverage.mark_ok(session, seller.id, "stock")
    today_s = msk_today.isoformat()
    await coverage.mark_days(session, seller.id, "sales", coverage.day_range(date_from, today_s), today_s)
    await coverage.mark_ok(session, seller.id, "sales")
    await session.flush()

    # «на сколько дней хватит остатка» теперь считается само и попадает в движок ставок
    digest = await get_digest(session, seller.id)
    products = {p.nm_id: p for p in (await session.scalars(
        select(Product).where(Product.seller_id == seller.id))).all()}
    for p in digest["products"]:
        product = products.get(p["nm_id"])
        if product is None:
            product = Product(seller_id=seller.id, nm_id=p["nm_id"])
            session.add(product)
        if p["days_left"] is not None:
            product.stock_days = p["days_left"]
        # выкуп в движок ставок: только когда заказов достаточно, иначе процент случаен
        if p.get("buyout_pct_30") is not None and (p.get("orders_qty_30") or 0) >= BUYOUT_MIN_ORDERS:
            product.buyout_pct = max(5.0, min(100.0, p["buyout_pct_30"]))
    if full:
        if mark is None:
            mark = AppSetting(key=mark_key)
            session.add(mark)
        mark.value = datetime.now(timezone.utc).isoformat()
    await session.commit()
    return len(rows)


def merge_stocks(report: dict[int, dict], funnel: dict[int, dict]) -> dict[int, dict]:
    """Остаток товара = склады WB + склад продавца (из воронки). В пути к клиенту — из отчёта об остатках."""
    out = {}
    for nm in set(report) | set(funnel):
        r, f = report.get(nm, {}), funnel.get(nm)
        if f is None:
            out[nm] = {**r, "wb_quantity": r.get("quantity"), "mp_quantity": None, "balance_sum": None}
            continue
        out[nm] = {"quantity": (f["wb"] or 0) + (f["mp"] or 0), "in_way": r.get("in_way", 0),
                   "article": r.get("article") or f.get("article"), "subject": r.get("subject") or f.get("subject"),
                   "wb_quantity": f["wb"], "mp_quantity": f["mp"], "balance_sum": f.get("balance_sum"),
                   "title": (f.get("title") or "")[:300] or None}
    return out


async def sync_funnel(session, seller: Seller, min_interval_hours: float = 2) -> int:
    """Воронка по дням за последние 7 дней (переходы, корзины, заказы, выкупы). WB даёт 3 запроса в минуту
    и 20 товаров на запрос, поэтому не чаще раза в min_interval_hours."""
    last = _funnel_sync.get(seller.id)
    if min_interval_hours and last and datetime.now(timezone.utc) - last < timedelta(hours=min_interval_hours):
        return 0
    client = WBClient(decrypt(seller.token_enc), seller.id)
    today = msk_now().date()
    start = (today - timedelta(days=FUNNEL_DAYS - 1)).isoformat()
    nm_ids = sorted({s.nm_id for s in (await session.scalars(select(Stock).where(Stock.seller_id == seller.id))).all()}
                    | {r.nm_id for r in (await session.scalars(select(SaleDay).where(
                        SaleDay.seller_id == seller.id, SaleDay.day >= (today - timedelta(days=30)).isoformat()))).all()})
    if not nm_ids:
        return 0
    rows = parsing.funnel_history(await client.funnel_history(nm_ids, start, today.isoformat()))
    await session.execute(delete(FunnelDay).where(FunnelDay.seller_id == seller.id, FunnelDay.day >= start))
    for r in rows:
        session.add(FunnelDay(seller_id=seller.id, **r))
    await session.commit()
    _funnel_sync[seller.id] = datetime.now(timezone.utc)
    return len(rows)


async def get_digest(session, seller_id: int) -> dict:
    rows = (await session.scalars(select(SaleDay).where(SaleDay.seller_id == seller_id))).all()
    days = [{"nm_id": r.nm_id, "day": r.day, "article": r.article, "orders_qty": r.orders_qty,
             "orders_sum": r.orders_sum, "cancels": r.cancels, "sales_qty": r.sales_qty,
             "sales_sum": r.sales_sum, "returns_qty": r.returns_qty} for r in rows]
    platform = await session.scalar(select(Seller.platform).where(Seller.id == seller_id))
    stock = {s.nm_id: {"quantity": s.quantity, "in_way": s.in_way, "article": s.article, "subject": s.subject}
             for s in (await session.scalars(select(Stock).where(Stock.seller_id == seller_id))).all()}
    ads: dict[int, dict] = {}
    seen = set()
    for it in (await session.scalars(select(Item).where(Item.seller_id == seller_id))).all():
        if (it.advert_id, it.nm_id) in seen:  # статистика общая для зон одной кампании
            continue
        seen.add((it.advert_id, it.nm_id))
        a = ads.setdefault(it.nm_id, {"spend": 0.0, "orders": 0, "revenue": 0.0})
        a["spend"] += it.spend
        a["orders"] += it.orders
        a["revenue"] += it.revenue
    today = msk_now().date()
    _, gaps = await coverage.known_days(session, seller_id, "sales", (today - timedelta(days=14)).isoformat(),
                                        (today - timedelta(days=1)).isoformat())
    out = sales.build_digest(days, stock, ads, today, complete=not gaps, buyouts=sales.buyouts_loaded(platform, rows))
    # расход на рекламу в сводке подтверждён, только если источник отвечает и кампании пришли все
    partial = await session.scalar(select(Item.id).where(Item.seller_id == seller_id, Item.stats_partial.is_(True)).limit(1))
    failed = ((await coverage.states(session, seller_id)).get("ads") or {}).get("error")
    stored = (await session.scalars(select(Item).where(Item.seller_id == seller_id))).all()
    doubt = dayspend.day_spend(stored, today.isoformat()).doubt  # неизвестен, просрочен или прошлых суток
    out["ads_complete"] = platform != "ozon" and not (partial or failed or doubt)
    return out
