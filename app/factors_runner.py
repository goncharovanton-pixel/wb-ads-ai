"""Факторы продаж: сбор снимков карточек (ProductDay), отчёт app/factors.py и еженедельные выводы ИИ в память.

Снимок дня копится сам:
  остатки WB и своего склада, локализация, рейтинг — из воронки при каждой синхронизации продаж (save_funnel);
  оценки (рейтинг, перцентиль в категории, число оценок, скрыт ли из каталога) — item-rating, дважды в сутки;
  позиция, видимость и переходы из поиска за вчера — search-report, дважды в сутки (нужна подписка «Джем»).
Раз в неделю ИИ читает отчёт и записывает выводы в долгую память (MemoryNote kind=lesson, source=ai), заменяя
старые выводы, которые новые данные опровергли. Так менеджер учится на всём, что получает, и не зависит от модели.
"""
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, select

from . import advisor, factors, memory
from .config import settings
from . import coverage
from .models import AdDay, AiLog, FunnelDay, MemoryNote, ProductDay, SaleDay, Stock
from .runner import msk_now
from .wb_client import WBError

log = logging.getLogger("factors")
WINDOW_DAYS = 60
LEARN_EVERY_DAYS = 7


async def save_snapshot(session, seller_id: int, day: str, rows: dict[int, dict]) -> int:
    """Дописать поля в снимок дня: пустые значения не затирают уже записанные."""
    if not rows:
        return 0
    have = {p.nm_id: p for p in (await session.scalars(select(ProductDay).where(
        ProductDay.seller_id == seller_id, ProductDay.day == day, ProductDay.nm_id.in_(list(rows))))).all()}
    for nm, vals in rows.items():
        p = have.get(nm)
        if p is None:
            p = ProductDay(seller_id=seller_id, nm_id=nm, day=day)
            session.add(p)
        for k, v in vals.items():
            if v is not None and hasattr(ProductDay, k):
                setattr(p, k, v)
    return len(rows)


async def save_funnel(session, seller_id: int, funnel: dict[int, dict]) -> int:
    """Из воронки (parsing.funnel_products) — остатки, локализация и рейтинг в снимок сегодняшнего дня (МСК)."""
    rows = {nm: {"wb_stock": f.get("wb"), "mp_stock": f.get("mp"), "localization": f.get("localization"),
                 "feedback_rating": f.get("rating")} for nm, f in funnel.items()}
    return await save_snapshot(session, seller_id, msk_now().date().isoformat(), rows)


async def sync_ratings(session, seller, client) -> int:
    from . import parsing
    today = msk_now().date()
    yesterday = today - timedelta(days=1)
    items = await client.item_rating((yesterday - timedelta(days=363)).isoformat(), yesterday.isoformat())
    return await save_snapshot(session, seller.id, today.isoformat(), parsing.item_rating(items))


async def sync_search(session, seller, client) -> int:
    """Позиция и видимость в поиске за вчера. Без подписки «Джем» WB отвечает ошибкой — это не авария."""
    from . import parsing
    day = (msk_now().date() - timedelta(days=1)).isoformat()
    nm_ids = sorted({s.nm_id for s in (await session.scalars(select(Stock).where(Stock.seller_id == seller.id))).all()})
    if not nm_ids:
        return 0
    try:
        products = await client.search_items(nm_ids, day, day)
    except WBError as e:
        if any(code in str(e) for code in ("-> 402", "-> 403")):
            raise WBError("отчёт «Поисковые запросы» доступен только с подпиской «Джем»: позиции и видимость не "
                          "собираются, остальные факторы считаются") from e
        raise
    return await save_snapshot(session, seller.id, day, parsing.search_items(products))


def _days(end, n: int) -> list[str]:
    return [(end - timedelta(days=i)).isoformat() for i in range(n - 1, -1, -1)]


async def build(session, seller_id: int, window: int = WINDOW_DAYS) -> dict:
    """Отчёт «что влияет на продажи» за последние window полных дней (без сегодняшнего)."""
    end = msk_now().date() - timedelta(days=1)
    days = _days(end, window)
    start = days[0]
    sales = [{"nm_id": r.nm_id, "day": r.day, "orders_qty": r.orders_qty, "orders_sum": r.orders_sum}
             for r in (await session.scalars(select(SaleDay).where(SaleDay.seller_id == seller_id, SaleDay.day >= start))).all()]
    funnel = [{"nm_id": f.nm_id, "day": f.day, "open_count": f.open_count, "cart_count": f.cart_count}
              for f in (await session.scalars(select(FunnelDay).where(FunnelDay.seller_id == seller_id, FunnelDay.day >= start))).all()]
    ads = [{"nm_id": a.nm_id, "day": a.day, "spend": a.spend, "orders": a.orders}
           for a in (await session.scalars(select(AdDay).where(AdDay.seller_id == seller_id, AdDay.day >= start))).all()]
    snaps = [{"nm_id": p.nm_id, "day": p.day, **{k: getattr(p, k) for k in factors.SNAP_FIELDS}}
             for p in (await session.scalars(select(ProductDay).where(ProductDay.seller_id == seller_id, ProductDay.day >= start))).all()]
    info = {s.nm_id: {"article": s.article, "subject": s.subject, "title": s.title}
            for s in (await session.scalars(select(Stock).where(Stock.seller_id == seller_id))).all()}
    ads_known, _ = await coverage.known_days(session, seller_id, "ads", start, days[-1])
    sales_known, _ = await coverage.known_days(session, seller_id, "sales", start, days[-1])
    rep = factors.report(days, sales, funnel, ads, snaps, info, ads_known=ads_known, sales_known=sales_known)
    last = await session.scalar(select(AiLog).where(AiLog.seller_id == seller_id, AiLog.kind == "factors")
                                .order_by(AiLog.id.desc()).limit(1))
    rep["learned"] = {"at": last.created_at, "text": last.answer, "model": last.model} if last else None
    return rep


async def learn(session, seller_id: int, memory_ctx: dict | None = None) -> dict:
    """Выводы ИИ по отчёту: текст для владельца в журнал, новые выводы — в долгую память."""
    rep = await build(session, seller_id)
    notes = (await session.scalars(select(MemoryNote).where(MemoryNote.seller_id == seller_id))).all()
    lessons = [n.text for n in notes if n.kind == "lesson"]
    data = factors.compact(rep) | {"prior": factors.RANKING_PRIOR, "lessons": lessons}
    raw = await advisor.learn_factors(data, memory_ctx)
    summary, new = memory.parse_lessons(raw, [n.text for n in notes])
    row = AiLog(seller_id=seller_id, kind="factors", question="Что влияет на продажи: выводы по данным магазина",
                answer=summary[:20000], model=memory.model_name())
    session.add(row)
    await session.flush()
    replaced = 0
    for n in new:
        old = n.pop("replaces", None)
        if old:  # заменяем только выводы самого ИИ: записи владельца не трогаем
            key = memory._key(old)
            for x in notes:
                if x.source == "ai" and x.kind == "lesson" and memory._key(x.text) == key:
                    await session.delete(x)
                    replaced += 1
        session.add(MemoryNote(seller_id=seller_id, source="ai", log_id=row.id, **n))
    await session.commit()
    return {"text": summary, "added": len(new), "replaced": replaced}


async def learn_if_due(session, seller_id: int) -> bool:
    """Раз в неделю, если ИИ подключён и есть хотя бы неделя снимков."""
    if not settings.llm_api_key:
        return False
    last = await session.scalar(select(AiLog.created_at).where(AiLog.seller_id == seller_id, AiLog.kind == "factors")
                                .order_by(AiLog.id.desc()).limit(1))
    if last is not None:
        last = last if last.tzinfo else last.replace(tzinfo=timezone.utc)
        if datetime.now(timezone.utc) - last < timedelta(days=LEARN_EVERY_DAYS):
            return False
    snap_days = await session.scalars(select(ProductDay.day).where(ProductDay.seller_id == seller_id).distinct())
    if len(snap_days.all()) < 7:
        return False
    await learn(session, seller_id)
    return True


async def cleanup(session, seller_id: int, keep_days: int = 400):
    cut = (msk_now().date() - timedelta(days=keep_days)).isoformat()
    await session.execute(delete(ProductDay).where(ProductDay.seller_id == seller_id, ProductDay.day < cut))
