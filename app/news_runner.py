"""Сбор изменений WB: новости, уведомления, тарифы, комиссии, замеры — и разбор новостей ИИ.

Идёт своим циклом раз в час, без runner.LOCK: строки кампаний не трогает, а лимиты этих методов WB
(1 запрос в минуту) могут задерживать цикл на минуты. Частота источников — ниже, в INTERVAL_H.
"""
import json
import logging
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import delete, func, select

from . import advisor, factors_runner, wb_news
from .config import settings
from .crypto import decrypt
from .db import Session
from .models import (CommissionRate, Item, Measurement, Product, SaleDay, Seller, TariffWarehouse, WbEvent, served)
from .runner import MSK, msk_now
from .wb_client import WBClient

log = logging.getLogger("wbads.news")

INTERVAL_H = {"news": 1, "notices": 1, "tariffs": 24, "commissions": 24, "measurements": 6, "volumes": 24,
              "ratings": 12, "search": 12}
FIRST_NEWS_DAYS = 30        # при первом запуске — новости за 30 дней
MEASURE_DAYS = 90           # замеры и штрафы за габариты — за 90 дней
ANALYZE_BATCH, ANALYZE_MAX = 8, 40  # разбор ИИ: по 8 сообщений, не больше 40 за проход
TARIFF_KEEP_DAYS = 180

_last: dict[tuple[int, str], datetime] = {}
status: dict[int, dict[str, str]] = {}  # последняя ошибка источника — для экрана


def _due(seller_id: int, source: str, force: bool) -> bool:
    last = _last.get((seller_id, source))
    return force or not last or datetime.now(timezone.utc) - last >= timedelta(hours=INTERVAL_H[source])


def msk_iso(value: str) -> str:
    """Дата WB (с поясом или Z) -> время МСК без пояса, «2026-12-08T14:10:35»: так даты сортируются строкой."""
    try:
        d = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return str(value)[:19]
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d.astimezone(MSK).strftime("%Y-%m-%dT%H:%M:%S")


async def _add_events(session, seller_id: int, events: list[dict]) -> int:
    if not events:
        return 0
    have = set((await session.execute(select(WbEvent.kind, WbEvent.ext_id).where(
        WbEvent.seller_id == seller_id))).all())
    added = 0
    for e in events:
        if (e["kind"], e["ext_id"]) in have:
            continue
        have.add((e["kind"], e["ext_id"]))
        session.add(WbEvent(seller_id=seller_id, **{**e, "date": msk_iso(e.get("date") or "")}))
        added += 1
    return added


async def sync_news(session, seller: Seller, client: WBClient) -> int:
    known = [int(i) for i in (await session.scalars(select(WbEvent.ext_id).where(
        WbEvent.seller_id == seller.id, WbEvent.kind == "news"))).all() if i.isdigit()]
    added, from_id = 0, (max(known) + 1 if known else None)  # fromID включает саму новость
    for _ in range(5):  # до 500 новостей за проход
        page = await (client.news(from_id=from_id) if from_id else
                      client.news(date_from=(date.today() - timedelta(days=FIRST_NEWS_DAYS)).isoformat()))
        added += await _add_events(session, seller.id, [wb_news.news_event(n) for n in page])
        ids = [int(n["id"]) for n in page if str(n.get("id", "")).isdigit()]
        if len(page) < 100 or not ids:
            break
        from_id = max(ids) + 1
    return added


async def sync_notices(session, seller: Seller, client: WBClient) -> int:
    return await _add_events(session, seller.id, [wb_news.notice_event(n) for n in await client.notifications(100)])


async def _snapshot(session, seller_id: int, day: str) -> list[dict]:
    rows = (await session.scalars(select(TariffWarehouse).where(
        TariffWarehouse.seller_id == seller_id, TariffWarehouse.day == day))).all()
    return [{c.name: getattr(r, c.name) for c in r.__table__.columns} for r in rows]


async def _store_tariffs(session, seller_id: int, day: str, rows: list[dict]):
    await session.execute(delete(TariffWarehouse).where(
        TariffWarehouse.seller_id == seller_id, TariffWarehouse.day == day))
    for r in rows:
        session.add(TariffWarehouse(seller_id=seller_id, day=day, **r))


async def sync_tariffs(session, seller: Seller, client: WBClient) -> int:
    today = msk_now().date().isoformat()
    data = await client.tariffs_box(today)
    rows = wb_news.tariff_rows(data)
    if not rows:
        return 0
    prev_day = await session.scalar(select(func.max(TariffWarehouse.day)).where(
        TariffWarehouse.seller_id == seller.id, TariffWarehouse.day < today))
    events = []
    announced = await session.scalar(select(func.count(WbEvent.id)).where(
        WbEvent.seller_id == seller.id, WbEvent.kind == "tariff", WbEvent.ext_id == f"next-{today}"))
    if prev_day and not announced:  # об изменении сегодня уже предупреждали заранее — не повторяем
        ev = wb_news.tariff_event(wb_news.tariff_changes(await _snapshot(session, seller.id, prev_day), rows), today, False)
        if ev:
            events.append(ev)
    await _store_tariffs(session, seller.id, today, rows)
    nxt = str(data.get("dtNextBox") or "")[:10]
    if len(nxt) == 10 and nxt > today:  # объявлены следующие тарифы: сравнить с сегодняшними заранее
        future = wb_news.tariff_rows(await client.tariffs_box(nxt))
        if future:
            await _store_tariffs(session, seller.id, nxt, future)
            ev = wb_news.tariff_event(wb_news.tariff_changes(rows, future), nxt, True)
            if ev:
                events.append(ev)
    old = (date.today() - timedelta(days=TARIFF_KEEP_DAYS)).isoformat()
    await session.execute(delete(TariffWarehouse).where(TariffWarehouse.seller_id == seller.id, TariffWarehouse.day < old))
    return await _add_events(session, seller.id, events)


async def our_subjects(session, seller_id: int) -> list[str]:
    """Категории WB, которые магазин продавал за 60 дней, от самой продаваемой."""
    since = (date.today() - timedelta(days=60)).isoformat()
    rows = (await session.execute(select(SaleDay.subject, func.sum(SaleDay.orders_qty)).where(
        SaleDay.seller_id == seller_id, SaleDay.day >= since, SaleDay.subject.is_not(None))
        .group_by(SaleDay.subject).order_by(func.sum(SaleDay.orders_qty).desc()))).all()
    return [s for s, _ in rows if s]


async def sync_commissions(session, seller: Seller, client: WBClient) -> int:
    rows = wb_news.commission_rows(await client.commissions())
    if not rows:
        return 0
    stored = {r.subject_id: r for r in (await session.scalars(select(CommissionRate).where(
        CommissionRate.seller_id == seller.id))).all()}
    old = {k: {c: getattr(v, c) for c in wb_news.COMM_FIELDS} for k, v in stored.items()}
    today = msk_now().date().isoformat()
    events = wb_news.commission_events(old, rows, set(await our_subjects(session, seller.id)), today) if old else []
    for r in rows:
        rec = stored.get(r["subject_id"])
        if rec is None:
            rec = CommissionRate(seller_id=seller.id, subject_id=r["subject_id"])
            session.add(rec)
        for k, v in r.items():
            setattr(rec, k, v)
        rec.updated_day = today
    return await _add_events(session, seller.id, events)


async def _articles(session, seller_id: int) -> dict[int, str]:
    return {nm: a for nm, a in (await session.execute(select(SaleDay.nm_id, SaleDay.article).where(
        SaleDay.seller_id == seller_id, SaleDay.article.is_not(None)))).all()}


async def sync_measurements(session, seller: Seller, client: WBClient) -> int:
    now = datetime.now(timezone.utc)
    start = (now - timedelta(days=MEASURE_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    end = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    first = not await session.scalar(select(func.count(Measurement.id)).where(Measurement.seller_id == seller.id))
    recent = (msk_now() - timedelta(days=14)).strftime("%Y-%m-%d")  # первый запуск: в ленту — только свежие
    have = {(k, d): m for k, d, m in [(m.kind, m.dim_id, m) for m in (await session.scalars(
        select(Measurement).where(Measurement.seller_id == seller.id))).all()]}
    articles = await _articles(session, seller.id)
    events = []
    for kind, call in (("warehouse", client.warehouse_measurements), ("penalty", client.measurement_penalties)):
        for raw in await call(start, end):
            m = wb_news.measurement_row(raw, kind)
            if not m["dim_id"]:
                continue
            m["dt"] = msk_iso(m["dt"])
            rec = have.get((kind, m["dim_id"]))
            if rec is None:
                session.add(Measurement(seller_id=seller.id, **m))
                if not first or m["dt"][:10] >= recent:
                    ev = wb_news.measurement_event(m, articles.get(m["nm_id"]))
                    events.append(ev)
            else:  # штраф могли подтвердить, отменить или сторнировать
                changed = rec.is_valid != m["is_valid"] or (rec.reversal or 0) != (m["reversal"] or 0)
                for k, v in m.items():
                    setattr(rec, k, v)
                if changed and kind == "penalty":
                    ev = wb_news.measurement_event(m, articles.get(m["nm_id"]))
                    ev["ext_id"] += f"-{'ok' if m['is_valid'] else 'cancel'}-{m['reversal'] or 0:g}"
                    ev["title"] = ("Штраф за габариты отменён" if m["is_valid"] is False else "Штраф за габариты обновлён") \
                        + ev["title"][ev["title"].find(":"):]
                    events.append(ev)
    return await _add_events(session, seller.id, events)


def volume_l(length, width, height) -> float | None:
    try:
        v = float(length) * float(width) * float(height) / 1000
    except (TypeError, ValueError):
        return None
    return round(v, 3) if v > 0 else None


async def sync_volumes(session, seller: Seller, client: WBClient) -> int:
    """Объём упаковки каждого товара: последний замер склада WB, иначе габариты из карточки."""
    measured: dict[int, float] = {}
    for m in (await session.scalars(select(Measurement).where(
            Measurement.seller_id == seller.id, Measurement.volume.is_not(None)).order_by(Measurement.dt))).all():
        if m.kind == "warehouse" or m.is_valid is not False:
            measured[m.nm_id] = m.volume
    try:
        cards = await client.cards_dimensions()
    except Exception as e:  # нет категории «Контент» — обойдёмся замерами
        log.warning("карточки, seller %s: %s", seller.id, e)
        cards = {}
    products = {p.nm_id: p for p in (await session.scalars(select(Product).where(Product.seller_id == seller.id))).all()}
    known = set(products) | set(cards) | set(measured) | {nm for nm, in (await session.execute(
        select(SaleDay.nm_id).where(SaleDay.seller_id == seller.id).distinct())).all()}
    n = 0
    for nm in known:
        vol, src = (measured[nm], "замер WB") if nm in measured else (volume_l(**{k: (cards.get(nm) or {}).get(k)
                                                                              for k in ("length", "width", "height")}), "карточка")
        card = cards.get(nm) or {}
        skus = card.get("skus")
        if vol is None and not skus and not card:
            continue
        p = products.get(nm)
        if p is None:
            p = Product(seller_id=seller.id, nm_id=nm)
            session.add(p)
        p.vendor_code = (card.get("vendor_code") or p.vendor_code or None)
        p.title = ((card.get("title") or "")[:300] or p.title)
        p.photo = ((card.get("photo") or "")[:500] or p.photo)
        if vol is not None:
            p.volume_l, p.volume_source = vol, src
            n += 1
        if skus:  # штрихкоды — для черновиков поставок на склады WB
            p.barcodes = json.dumps(skus, ensure_ascii=False)
    return n


async def shop_profile(session, seller_id: int) -> dict:
    """Что ИИ нужно знать о магазине, чтобы решить, касается ли его новость."""
    since = (date.today() - timedelta(days=30)).isoformat()
    orders, fbs = (await session.execute(select(func.sum(SaleDay.orders_qty), func.sum(SaleDay.fbs_qty)).where(
        SaleDay.seller_id == seller_id, SaleDay.day >= since))).one()
    campaigns = await session.scalar(select(func.count(func.distinct(Item.advert_id))).where(Item.seller_id == seller_id))
    return {"categories": (await our_subjects(session, seller_id))[:25],
            "fbs_share_pct": round((fbs or 0) / orders * 100) if orders else None,
            "works_from_own_warehouse": bool(orders and (fbs or 0) / orders > 0.5),
            "ad_campaigns": campaigns or 0, "uses_api": True, "country": "Россия"}


async def analyze(session, seller_id: int, limit: int = ANALYZE_MAX) -> int:
    """Разбор ИИ новых новостей и уведомлений (код считает только события тарифов, комиссий и замеров)."""
    if not settings.llm_api_key:
        return 0
    todo = (await session.scalars(select(WbEvent).where(
        WbEvent.seller_id == seller_id, WbEvent.analyzed.is_(False)).order_by(WbEvent.date.desc()).limit(limit))).all()
    if not todo:
        return 0
    profile = await shop_profile(session, seller_id)
    done = 0
    for i in range(0, len(todo), ANALYZE_BATCH):
        part = todo[i:i + ANALYZE_BATCH]
        res = await advisor.classify_events(profile, [
            {"id": e.id, "kind": e.kind, "date": e.date, "title": e.title, "text": e.text, "tags": e.tags} for e in part],
            model=settings.llm_fast_model)
        by_id = {e.id: e for e in part}
        for r in res:
            e = by_id.get(r["id"]) or by_id.get(int(r["id"]) if str(r["id"]).isdigit() else None)
            if e is None:
                continue
            e.topic, e.importance, e.relevant, e.facts, e.analyzed = (
                r["topic"], r["importance"], r["relevant"], r["facts"], True)
            done += 1
        await session.commit()
    return done


SOURCES = (("news", sync_news), ("notices", sync_notices), ("tariffs", sync_tariffs),
           ("commissions", sync_commissions), ("measurements", sync_measurements), ("volumes", sync_volumes),
           ("ratings", factors_runner.sync_ratings), ("search", factors_runner.sync_search))
SOURCE_NAMES = {"news": "новости", "notices": "уведомления", "tariffs": "тарифы", "commissions": "комиссии",
                "measurements": "замеры", "volumes": "габариты товаров", "analyze": "разбор ИИ",
                "ratings": "рейтинг и отзывы", "search": "позиции в поиске", "learn": "выводы о факторах продаж"}


async def sync_seller(session, seller: Seller, force: bool = False) -> dict:
    client = WBClient(decrypt(seller.token_enc), seller.id)
    result, st = {}, status.setdefault(seller.id, {})
    for name, fn in SOURCES:
        if not _due(seller.id, name, force):
            continue
        try:
            result[name] = await fn(session, seller, client)
            await session.commit()
            st.pop(name, None)
        except Exception as e:
            log.warning("%s, seller %s: %s", name, seller.id, e)
            await session.rollback()
            st[name] = str(e)[:300]
        _last[(seller.id, name)] = datetime.now(timezone.utc)  # и после ошибки: не долбим WB каждую минуту
    try:
        result["analyze"] = await analyze(session, seller.id)
        st.pop("analyze", None)
    except Exception as e:
        log.warning("analyze, seller %s: %s", seller.id, e)
        await session.rollback()
        st["analyze"] = str(e)[:300]
    try:  # раз в неделю ИИ делает выводы о том, что влияет на продажи, и пишет их в долгую память
        result["learn"] = await factors_runner.learn_if_due(session, seller.id)
        st.pop("learn", None)
    except Exception as e:
        log.warning("learn, seller %s: %s", seller.id, e)
        await session.rollback()
        st["learn"] = str(e)[:300]
    return result


async def run_all():
    async with Session() as session:
        seller_ids = (await session.scalars(select(Seller.id).where(Seller.platform == "wb", served()))).all()
    for sid in seller_ids:
        async with Session() as session:
            seller = await session.get(Seller, sid)
            try:
                await sync_seller(session, seller)
            except Exception:
                log.exception("wb news, seller %s", sid)
