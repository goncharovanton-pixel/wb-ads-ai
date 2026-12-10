"""Кластеры запросов: сбор статистики, советы по исключению и ставкам, применение исключений."""
import copy
import json
import logging
from datetime import date, timedelta
from typing import Optional

from sqlalchemy import delete, select

from . import clusters as cl
from . import engine as eng
from . import parsing
from .crypto import decrypt
from .models import Cluster, ClusterAction, ClusterConfig, Item, Product, Seller
from .runner import RULE_FIELDS, get_rule
from .wb_client import WBClient

log = logging.getLogger("clusters")


async def get_config(session, seller_id: int) -> dict:
    row = await session.get(ClusterConfig, seller_id)
    if row is None:
        return copy.deepcopy(cl.DEFAULT_CONFIG)
    return cl.validate(json.loads(row.data))


async def save_config(session, seller_id: int, config: dict) -> dict:
    config = cl.validate(config)
    row = await session.get(ClusterConfig, seller_id)
    if row is None:
        session.add(ClusterConfig(seller_id=seller_id, data=json.dumps(config, ensure_ascii=False)))
    else:
        row.data = json.dumps(config, ensure_ascii=False)
    await session.commit()
    return config


async def _search_items(session, seller_id: int) -> dict[tuple[int, int], Item]:
    """Активные кампании с ручной ставкой в поиске: только у них есть кластеры."""
    rows = (await session.scalars(select(Item).where(
        Item.seller_id == seller_id, Item.status == 9,
        Item.bid_type == "manual", Item.placement == "search"))).all()
    return {(i.advert_id, i.nm_id): i for i in rows}


async def sync_clusters(session, seller: Seller) -> int:
    """Тянет статистику кластеров за окно из стратегии. Возвращает число кластеров."""
    items = await _search_items(session, seller.id)
    rows = []
    if items:
        rule = await get_rule(session, seller.id)
        days = max(1, min(31, rule.window_days))
        from .runner import msk_now
        end = msk_now().date()  # сутки WB — по Москве, как и остальная статистика
        begin = end - timedelta(days=days - 1)
        client = WBClient(decrypt(seller.token_enc), seller.id)
        pairs = [{"advert_id": a, "nm_id": n} for a, n in sorted(items)]
        rows = parsing.cluster_stats(
            await client.normquery_stats(pairs, begin.isoformat(), end.isoformat()))
    await session.execute(delete(Cluster).where(Cluster.seller_id == seller.id))
    for r in rows:
        if r["advert_id"] is not None and r["nm_id"] is not None:
            session.add(Cluster(seller_id=seller.id, **r))
    await session.commit()
    return len(rows)


async def build_actions(session, seller_id: int, config: Optional[dict] = None) -> list[dict]:
    """Считает советы по кластерам, ничего не записывая. Используется и для предпросмотра."""
    if config is None:
        config = await get_config(session, seller_id)
    row = await get_rule(session, seller_id)
    rule = eng.Rule(**{f: getattr(row, f) for f in RULE_FIELDS})
    products = {p.nm_id: p for p in (await session.scalars(
        select(Product).where(Product.seller_id == seller_id))).all()}
    items = await _search_items(session, seller_id)
    found = (await session.scalars(select(Cluster).where(Cluster.seller_id == seller_id))).all()

    sums: dict[tuple[int, int], list] = {}  # средняя конверсия клик→заказ товара в кампании
    for c in found:
        acc = sums.setdefault((c.advert_id, c.nm_id), [0, 0])
        acc[0] += c.orders or 0
        acc[1] += c.clicks or 0
    avg_cr = {k: o / cl_ for k, (o, cl_) in sums.items() if o and cl_}

    out = []
    for c in found:
        item = items.get((c.advert_id, c.nm_id))
        if item is None:
            continue
        p = products.get(c.nm_id)
        eco = eng.Economics(p.margin, p.buyout_pct, p.stock_days) if p else eng.Economics()
        aov = item.revenue / item.orders if item.orders else None
        base = {"advert_id": c.advert_id, "nm_id": c.nm_id, "norm_query": c.norm_query,
                "spend": c.spend, "views": c.views, "clicks": c.clicks, "orders": c.orders}
        reason = cl.evaluate(
            cl.Cluster(c.norm_query, c.views, c.clicks, c.atbs, c.orders, c.spend),
            config, eng.allowed_cpo(eng.product_rule(rule, p.strategy if p else None,
                                                     p.target_drr if p else None, p.margin if p else None),
                                    eco, aov), avg_cr.get((c.advert_id, c.nm_id)))
        if reason:
            out.append({**base, "kind": "exclude", "old_bid": None, "new_bid": None, "reason": reason})
            continue
        r = eng.product_rule(rule, p.strategy if p else None, p.target_drr if p else None,
                             p.margin if p else None)
        if eco.stock_days is not None and eco.stock_days < r.low_stock_days:
            continue  # мало остатка: ставку всей зоны уже снижает движок, совет на каждый кластер — шум
        if aov and item.payment_type == "cpm":
            res = eng.decide("cpm", item.bid, item.min_bid,
                             eng.Stats(c.views, c.clicks, c.orders, c.spend, c.orders * aov), r, eco)
            if res.new_bid is not None:
                out.append({**base, "kind": "bid", "old_bid": item.bid, "new_bid": res.new_bid,
                            "reason": res.reason})
    out.sort(key=lambda a: -a["spend"])
    return out


async def decide_clusters(session, seller: Seller) -> int:
    await session.execute(delete(ClusterAction).where(
        ClusterAction.seller_id == seller.id, ClusterAction.status == "proposed"))
    actions = await build_actions(session, seller.id)
    for a in actions:
        session.add(ClusterAction(
            seller_id=seller.id, advert_id=a["advert_id"], nm_id=a["nm_id"],
            norm_query=a["norm_query"], kind=a["kind"], old_bid=a["old_bid"],
            new_bid=a["new_bid"], spend=a["spend"], reason=a["reason"]))
    await session.commit()
    return len(actions)


async def apply_exclusion(session, seller: Seller, action: ClusterAction):
    """Добавляет кластер в минус-фразы. Вызывать только при DRY_RUN=false."""
    client = WBClient(decrypt(seller.token_enc), seller.id)
    try:
        current = parsing.minus_phrases(
            await client.get_minus(action.advert_id, action.nm_id), action.advert_id, action.nm_id)
        if current is None:
            action.status = "failed"
            action.error = ("Не удалось прочитать текущие минус-фразы. Ничего не меняю, "
                            "чтобы не стереть уже заданные.")
            return
        if action.norm_query not in current:
            await client.set_minus(action.advert_id, action.nm_id, current + [action.norm_query])
    except Exception as e:
        action.status, action.error = "failed", str(e)[:500]
        return
    action.status, action.error = "applied", None
