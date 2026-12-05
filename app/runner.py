"""Цикл работы: собрать данные из кабинета -> посчитать ставки -> предложить или применить."""
import dataclasses
import logging
from datetime import date, timedelta

from sqlalchemy import delete, select, update

from . import engine as eng
from . import parsing
from .config import settings
from .crypto import decrypt
from .db import Session
from .models import AdDay, Decision, Item, Product, RuleRow, Seller, now
from .wb_client import WBClient, WBError

log = logging.getLogger("runner")
RULE_FIELDS = [f.name for f in dataclasses.fields(eng.Rule)]
AD_HISTORY_DAYS = 30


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
        end = date.today()
        begin = end - timedelta(days=days - 1)
        history_begin = end - timedelta(days=AD_HISTORY_DAYS - 1)  # 30 дней — для прибыли за месяц
        raw = await client.fullstats(advert_ids, min(begin, history_begin).isoformat(), end.isoformat())
        stats = parsing.fullstats(raw, today=end.isoformat(), since=begin.isoformat())
        await session.execute(delete(AdDay).where(AdDay.seller_id == seller.id,
                                                  AdDay.day >= min(begin, history_begin).isoformat()))
        for (nm_id, day), spend in parsing.ad_days(raw).items():
            session.add(AdDay(seller_id=seller.id, nm_id=nm_id, day=day, spend=spend))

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


async def apply_decision(session, seller: Seller, d: Decision):
    """Отправляет ставку в WB. Вызывать только при DRY_RUN=false."""
    client = WBClient(decrypt(seller.token_enc), seller.id)
    try:
        await client.set_bid(d.advert_id, d.nm_id, d.placement, d.new_bid)
    except Exception as e:
        d.status, d.error = "failed", str(e)[:500]
        return
    d.status, d.error = "applied", None
    await session.execute(update(Item).where(
        Item.seller_id == seller.id, Item.advert_id == d.advert_id,
        Item.nm_id == d.nm_id, Item.placement == d.placement).values(bid=d.new_bid))


async def decide_seller(session, seller: Seller) -> int:
    """Пересчитывает ставки по активным кампаниям. Возвращает число новых решений."""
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

    created = []
    for it in items:
        p = products.get(it.nm_id)
        eco = eng.Economics(p.margin, p.buyout_pct, p.stock_days) if p else eng.Economics()
        budget = p.daily_budget if p else None
        if budget and spent_today.get(it.nm_id, 0.0) >= budget:
            # Мягкое ограничение: ставка на минимум. Остановка кампании — следующий шаг развития.
            if not it.min_bid or it.bid <= it.min_bid:
                continue
            res = eng.Result(it.min_bid, f"Дневной бюджет {budget:g} ₽ исчерпан "
                                         f"(потрачено {spent_today[it.nm_id]:.0f} ₽) — ставка на минимум")
        else:
            res = eng.decide(it.payment_type, it.bid, it.min_bid,
                             eng.Stats(it.views, it.clicks, it.orders, it.spend, it.revenue),
                             eng.apply_strategy(rule, p.strategy if p else None), eco)
        if res.new_bid is None:
            continue
        d = Decision(seller_id=seller.id, advert_id=it.advert_id, nm_id=it.nm_id,
                     placement=it.placement, payment_type=it.payment_type,
                     old_bid=it.bid, new_bid=res.new_bid, reason=res.reason)
        session.add(d)
        created.append(d)
    await session.flush()

    if not settings.dry_run:  # автоприменение — только для товаров с включённым ИИ
        for d in created:
            p = products.get(d.nm_id)
            if p and p.ai_enabled:
                await apply_decision(session, seller, d)
    await session.commit()
    return len(created)


async def run_all():
    """Плановый проход по всем кабинетам. Ошибка одного кабинета не роняет остальные."""
    async with Session() as session:
        seller_ids = (await session.scalars(select(Seller.id))).all()
    for sid in seller_ids:
        async with Session() as session:
            seller = await session.get(Seller, sid)
            try:
                await sync_seller(session, seller)
                await decide_seller(session, seller)
                from . import cluster_runner  # импорт здесь: модуль сам импортирует runner
                try:  # сбой кластеров не должен отменять основную синхронизацию
                    await cluster_runner.sync_clusters(session, seller)
                    await cluster_runner.decide_clusters(session, seller)
                except Exception:
                    log.exception("clusters, seller %s", sid)
                    await session.rollback()
                    await session.refresh(seller)  # rollback сбрасывает объект продавца
                try:
                    from . import sales_runner
                    await sales_runner.sync_sales(session, seller)
                except Exception:
                    log.exception("sales, seller %s", sid)
                    await session.rollback()
                    await session.refresh(seller)  # rollback сбрасывает объект продавца
                try:  # финансовый отчёт меняется раз в неделю — тянем не чаще раза в 6 часов
                    from . import finance_runner
                    await finance_runner.sync_finance(session, seller, min_interval_hours=6)
                except Exception:
                    log.exception("finance, seller %s", sid)
                    await session.rollback()
                    await session.refresh(seller)  # rollback сбрасывает объект продавца
            except Exception as e:
                log.exception("seller %s", sid)
                await session.rollback()
                seller = await session.get(Seller, sid)
                seller.last_error = str(e)[:500]
                await session.commit()
