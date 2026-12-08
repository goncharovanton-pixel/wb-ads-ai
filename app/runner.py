"""Цикл работы: собрать данные из кабинета -> посчитать ставки -> предложить или применить."""
import asyncio
import dataclasses
import logging
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import delete, select, update

from . import engine as eng
from . import parsing
from .config import settings
from .crypto import decrypt
from .db import Session
from .models import AdDay, BidChange, Cluster, Decision, Item, Product, RuleRow, Seller, now
from .wb_client import WBClient, WBError

log = logging.getLogger("runner")
RULE_FIELDS = [f.name for f in dataclasses.fields(eng.Rule)]
AD_HISTORY_DAYS = 30
MSK = ZoneInfo("Europe/Moscow")  # сутки, дневной бюджет и статистика WB — по Москве
# Тяжёлая синхронизация, быстрый цикл ставок и кнопка «Обновить» не должны идти одновременно:
# каждая пересобирает строки кампаний.
LOCK = asyncio.Lock()
EXTERNAL = "Ставку поменяли вне сервиса: в кабинете WB или другим сервисом"


def msk_now() -> datetime:
    return datetime.now(MSK)


def _note_external(session, seller_id: int, old_bids: dict, rows) -> int:
    """Записывает в историю ставки, которые изменились не через сервис."""
    n = 0
    for r in rows:
        key = (r["advert_id"], r["nm_id"], r["placement"])
        old = old_bids.get(key)
        if old is not None and abs(old - r["bid"]) >= 0.005:
            session.add(BidChange(seller_id=seller_id, advert_id=key[0], nm_id=key[1], placement=key[2],
                                  old_bid=old, new_bid=r["bid"], source="external", reason=EXTERNAL))
            n += 1
    return n


async def get_rule(session, seller_id: int) -> RuleRow:
    rule = await session.get(RuleRow, seller_id)
    if rule is None:
        rule = RuleRow(seller_id=seller_id)
        session.add(rule)
        await session.flush()
    return rule


async def sync_seller(session, seller: Seller) -> int:
    """Тянет кампании, ставки, минимальные ставки и статистику. Возвращает число строк."""
    client = WBClient(decrypt(seller.token_enc), seller.id)
    rule = await get_rule(session, seller.id)

    ids = parsing.campaign_ids(await client.campaigns_count())
    rows = parsing.adverts(await client.adverts(ids)) if ids else []

    stats = {}
    advert_ids = sorted({r["advert_id"] for r in rows})
    if advert_ids:
        days = max(1, min(31, rule.window_days))
        end = msk_now().date()
        begin = end - timedelta(days=days - 1)
        history_begin = end - timedelta(days=AD_HISTORY_DAYS - 1)  # 30 дней — для прибыли за месяц
        raw = await client.fullstats(advert_ids, min(begin, history_begin).isoformat(), end.isoformat())
        stats = parsing.fullstats(raw, today=end.isoformat(), since=begin.isoformat())
        await session.execute(delete(AdDay).where(AdDay.seller_id == seller.id,
                                                  AdDay.day >= min(begin, history_begin).isoformat()))
        for (nm_id, day), x in parsing.ad_days(raw).items():
            session.add(AdDay(seller_id=seller.id, nm_id=nm_id, day=day, **x))

    floors: dict[tuple[int, int, str], float] = {}
    groups: dict[tuple[int, str], set[int]] = {}
    for r in rows:
        groups.setdefault((r["advert_id"], r["payment_type"]), set()).add(r["nm_id"])
    for (advert_id, payment_type), nm_ids in groups.items():
        try:
            found = parsing.min_bids(await client.min_bids(advert_id, sorted(nm_ids), payment_type))
        except WBError as e:  # без минимальной ставки работать можно, просто без нижней границы
            log.warning("min bids %s: %s", advert_id, e)
            continue
        for (nm_id, zone), rub in found.items():
            floors[(advert_id, nm_id, zone)] = rub

    old_bids = {(i.advert_id, i.nm_id, i.placement): i.bid for i in (await session.scalars(
        select(Item).where(Item.seller_id == seller.id))).all()}
    _note_external(session, seller.id, old_bids, rows)
    await session.execute(delete(Item).where(Item.seller_id == seller.id))
    for r in rows:
        st = stats.get((r["advert_id"], r["nm_id"]), {})
        session.add(Item(seller_id=seller.id, **r,
                         min_bid=floors.get((r["advert_id"], r["nm_id"], r["placement"])),
                         views=st.get("views", 0), clicks=st.get("clicks", 0),
                         orders=st.get("orders", 0), spend=st.get("spend", 0.0),
                         revenue=st.get("revenue", 0.0), spend_today=st.get("spend_today", 0.0)))
    seller.last_sync = now()
    seller.last_error = None
    await session.commit()
    return len(rows)


async def apply_decision(session, seller: Seller, d: Decision, source: str = "user"):
    """Отправляет ставку в WB. Вызывать только при DRY_RUN=false.
    source: user — по кнопке, auto — автопилот (для истории ставок)."""
    client = WBClient(decrypt(seller.token_enc), seller.id)
    try:
        await client.set_bid(d.advert_id, d.nm_id, d.placement, d.new_bid)
    except Exception as e:
        d.status, d.error = "failed", str(e)[:500]
        return
    d.status, d.error = "applied", None
    session.add(BidChange(seller_id=seller.id, advert_id=d.advert_id, nm_id=d.nm_id, placement=d.placement,
                          old_bid=d.old_bid, new_bid=d.new_bid, source=source, reason=d.reason))
    await session.execute(update(Item).where(
        Item.seller_id == seller.id, Item.advert_id == d.advert_id,
        Item.nm_id == d.nm_id, Item.placement == d.placement).values(bid=d.new_bid))


async def _zone_stats(session, seller_id: int, items) -> dict[tuple[int, int, str], eng.Stats]:
    """Статистика по зонам: поиск — сумма поисковых кластеров, рекомендации — остаток."""
    search: dict[tuple[int, int], eng.Stats] = {}
    for c in (await session.scalars(select(Cluster).where(Cluster.seller_id == seller_id))).all():
        st = search.setdefault((c.advert_id, c.nm_id), eng.Stats())
        st.views += c.views or 0
        st.clicks += c.clicks or 0
        st.orders += c.orders or 0
        st.spend += c.spend or 0.0
    zones: dict[tuple[int, int], list] = {}
    for it in items:
        zones.setdefault((it.advert_id, it.nm_id), []).append(it)
    out = {}
    for (aid, nm), its in zones.items():
        first = its[0]
        total = eng.Stats(first.views, first.clicks, first.orders, first.spend, first.revenue)
        for z, st in eng.split_zones(total, search.get((aid, nm)), [i.placement for i in its]).items():
            out[(aid, nm, z)] = st
    return out


ZONE_NAMES = {"search": "Поиск", "recommendations": "Рекомендации", "combined": "Поиск и рекомендации"}


async def decide_seller(session, seller: Seller) -> int:
    """Пересчитывает ставки по активным кампаниям. Возвращает число новых решений.

    Без дневного бюджета ставка идёт к расчётной по экономике товара. С бюджетом — по темпу его
    расхода (как XWAY), а расчётная ставка служит потолком. Зона без заказов при заказах в другой
    зоне уходит на минимум.
    """
    row = await get_rule(session, seller.id)
    rule = eng.Rule(**{f: getattr(row, f) for f in RULE_FIELDS})
    products = {p.nm_id: p for p in (await session.scalars(
        select(Product).where(Product.seller_id == seller.id))).all()}
    items = (await session.scalars(
        select(Item).where(Item.seller_id == seller.id, Item.status == 9))).all()

    # прошлые непринятые советы устарели — заменяем свежими
    await session.execute(delete(Decision).where(
        Decision.seller_id == seller.id, Decision.status == "proposed"))

    # расход товара за сегодня: статистика общая для зон одной кампании, считаем кампанию один раз
    spent_today: dict[int, float] = {}
    seen = set()
    for it in items:
        if (it.advert_id, it.nm_id) not in seen:
            seen.add((it.advert_id, it.nm_id))
            spent_today[it.nm_id] = spent_today.get(it.nm_id, 0.0) + (it.spend_today or 0.0)

    zstats = await _zone_stats(session, seller.id, items)
    orders_by_zone: dict[tuple[int, str], int] = {}  # (товар, зона) -> заказы по всем кампаниям
    for it in items:
        st = zstats.get((it.advert_id, it.nm_id, it.placement))
        it.z_views, it.z_clicks, it.z_orders, it.z_spend = (
            (st.views, st.clicks, st.orders, round(st.spend, 2)) if st else (None, None, None, None))
        if st:
            orders_by_zone[(it.nm_id, it.placement)] = orders_by_zone.get((it.nm_id, it.placement), 0) + st.orders

    t = msk_now()
    share = eng.plan_share(t.hour, t.minute)
    created = []
    for it in items:
        p = products.get(it.nm_id)
        eco = eng.Economics(p.margin, p.buyout_pct, p.stock_days) if p else eng.Economics()
        r = eng.product_rule(rule, p.strategy if p else None, p.target_drr if p else None,
                             p.margin if p else None)
        budget = p.daily_budget if p else None
        st = zstats.get((it.advert_id, it.nm_id, it.placement)) or eng.Stats(
            it.views, it.clicks, it.orders, it.spend, it.revenue)
        econ = eng.decide(it.payment_type, it.bid, it.min_bid, st, r, eco)
        other = sum(n for (nm, z), n in orders_by_zone.items() if nm == it.nm_id and z != it.placement)
        low_stock = eco.stock_days is not None and eco.stock_days < r.low_stock_days
        floor = it.min_bid or 0.0

        if budget and spent_today.get(it.nm_id, 0.0) >= budget:
            res = eng.pace(it.payment_type, it.bid, it.min_bid, r, budget, spent_today[it.nm_id], share)
        elif low_stock:
            res = econ
        elif it.placement != "combined" and it.placement in ("search", "recommendations") \
                and (it.nm_id, it.placement) in orders_by_zone and eng.idle_zone(st, other, r):
            res = eng.Result(floor if it.bid > floor else None,
                             f"{ZONE_NAMES[it.placement]}: {st.clicks} кликов без заказов, а в другой зоне "
                             f"{other} заказов — ставка на минимум, бюджет уйдёт туда, где покупают")
        elif budget:
            ceiling = econ.target if st.orders else None  # без заказов экономика ставку не ограничит
            res = eng.pace(it.payment_type, it.bid, it.min_bid, r, budget,
                           spent_today.get(it.nm_id, 0.0), share, ceiling)
        else:
            res = econ
        if res.new_bid is None or res.new_bid == it.bid:
            continue
        d = Decision(seller_id=seller.id, advert_id=it.advert_id, nm_id=it.nm_id,
                     placement=it.placement, payment_type=it.payment_type,
                     old_bid=it.bid, new_bid=res.new_bid, reason=res.reason)
        session.add(d)
        created.append(d)
    await session.flush()

    # автоприменение: сервис не в DRY_RUN, владелец отдал управление рекламой (кабинет) и включил ИИ у товара
    if not settings.dry_run and seller.autopilot:
        for d in created:
            p = products.get(d.nm_id)
            if p and p.ai_enabled:
                await apply_decision(session, seller, d, source="auto")
    await session.commit()
    return len(created)


async def pace_seller(session, seller: Seller) -> int:
    """Быстрый цикл: свежие ставки и расход за сегодня по активным кампаниям, пересчёт ставок.
    Тяжёлую статистику за окно не трогает — её обновляет sync_seller."""
    items = (await session.scalars(select(Item).where(Item.seller_id == seller.id, Item.status == 9))).all()
    ids = sorted({i.advert_id for i in items})
    if not ids:
        return 0
    client = WBClient(decrypt(seller.token_enc), seller.id)
    rows = parsing.adverts(await client.adverts(ids))
    by_key = {(i.advert_id, i.nm_id, i.placement): i for i in items}
    _note_external(session, seller.id, {k: i.bid for k, i in by_key.items()}, rows)
    for r in rows:
        it = by_key.get((r["advert_id"], r["nm_id"], r["placement"]))
        if it:
            it.bid, it.status = r["bid"], r["status"]
    today = msk_now().date().isoformat()
    stats = parsing.fullstats(await client.fullstats(ids, today, today), today=today)
    for it in items:
        it.spend_today = stats.get((it.advert_id, it.nm_id), {}).get("spend_today", 0.0)
    await session.flush()
    return await decide_seller(session, seller)


async def run_all():
    """Плановый проход по всем кабинетам. Ошибка одного кабинета не роняет остальные."""
    async with Session() as session:
        seller_ids = (await session.scalars(select(Seller.id))).all()
    for sid in seller_ids:
        await run_seller(sid)


async def run_seller(sid: int):
    """Полный проход по одному кабинету (плановый цикл и первая загрузка нового кабинета)."""
    if True:  # отступ сохранён от прежнего цикла в run_all
        async with LOCK, Session() as session:
            seller = await session.get(Seller, sid)
            if seller is None:
                return
            try:
                ads_error = None
                try:  # реклама: сбой (например, лимит WB) не должен отменять продажи, воронку и финансы
                    await sync_seller(session, seller)
                    from . import cluster_runner  # импорт здесь: модуль сам импортирует runner
                    try:  # кластеры до ставок: по ним статистика делится на поиск и рекомендации
                        await cluster_runner.sync_clusters(session, seller)
                    except Exception:
                        log.exception("clusters, seller %s", sid)
                        await session.rollback()
                        await session.refresh(seller)  # rollback сбрасывает объект продавца
                    await decide_seller(session, seller)
                    try:  # сбой кластеров не должен отменять основную синхронизацию
                        await cluster_runner.decide_clusters(session, seller)
                    except Exception:
                        log.exception("cluster actions, seller %s", sid)
                        await session.rollback()
                        await session.refresh(seller)
                except Exception as e:
                    log.exception("ads, seller %s", sid)
                    await session.rollback()
                    await session.refresh(seller)
                    ads_error = f"Реклама: {e}"[:500]
                try:
                    from . import sales_runner
                    await sales_runner.sync_sales(session, seller)
                except Exception:
                    log.exception("sales, seller %s", sid)
                    await session.rollback()
                    await session.refresh(seller)  # rollback сбрасывает объект продавца
                try:  # воронка по дням: лимит WB жёсткий, поэтому не чаще раза в 2 часа
                    from . import sales_runner
                    await sales_runner.sync_funnel(session, seller, min_interval_hours=2)
                except Exception:
                    log.exception("funnel, seller %s", sid)
                    await session.rollback()
                    await session.refresh(seller)
                try:  # финансовый отчёт меняется раз в неделю — тянем не чаще раза в 6 часов
                    from . import finance_runner
                    await finance_runner.sync_finance(session, seller, min_interval_hours=6)
                except Exception:
                    log.exception("finance, seller %s", sid)
                    await session.rollback()
                    await session.refresh(seller)  # rollback сбрасывает объект продавца
                if ads_error:  # остальное собрали — ошибку рекламы показываем в панели
                    seller.last_error = ads_error
                    await session.commit()
            except Exception as e:
                log.exception("seller %s", sid)
                await session.rollback()
                seller = await session.get(Seller, sid)
                seller.last_error = str(e)[:500]
                await session.commit()


async def pace_all():
    """Быстрый цикл ставок по всем кабинетам. Ошибка одного кабинета не роняет остальные."""
    async with Session() as session:
        seller_ids = (await session.scalars(select(Seller.id))).all()
    for sid in seller_ids:
        async with LOCK, Session() as session:
            seller = await session.get(Seller, sid)
            try:
                await pace_seller(session, seller)
            except Exception:
                log.exception("bid cycle, seller %s", sid)
                await session.rollback()
            try:
                from .budget_runner import topup_seller  # здесь, чтобы не было циклического импорта
                await topup_seller(session, seller)
            except Exception:
                log.exception("budget top-up, seller %s", sid)
                await session.rollback()
