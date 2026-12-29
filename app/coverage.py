"""Полнота и свежесть данных: за какие дни источник отдал полный ответ и когда это было.

Без этого «нет данных» неотличимо от «ноль»: в таблицах продаж и рекламы строк нет в обоих случаях.
Источники: sales — заказы и выкупы, ads — статистика кампаний, stock — остатки, finance — финотчёт.
День считается закрытым и полным, только если источник ответил после конца этих суток (МСК).
Кабинеты, загруженные до появления таблиц, работают по прежнему правилу: известно с первого дня данных."""
from datetime import date, datetime, timedelta
from typing import Iterable, Optional

from sqlalchemy import delete, select

from .models import AdDay, DataDay, SaleDay, SourceState, now

SOURCES = ("sales", "ads", "stock", "finance")


def day_range(start: str, end: str) -> list[str]:
    a, b = date.fromisoformat(start), date.fromisoformat(end)
    return [(a + timedelta(days=i)).isoformat() for i in range((b - a).days + 1)]


async def mark_days(session, seller_id: int, source: str, days: Iterable[str], today: str,
                    gaps: Optional[dict[str, str]] = None) -> None:
    """Источник ответил по этим дням. gaps — дни, где ответ неполный: {день: причина}."""
    days, gaps = sorted(set(days)), gaps or {}
    if not days:
        return
    await session.execute(delete(DataDay).where(DataDay.seller_id == seller_id, DataDay.source == source,
                                                DataDay.day.in_(days)))
    t = now()
    for d in days:
        note = gaps.get(d) or ("сутки ещё идут" if d >= today else None)
        session.add(DataDay(seller_id=seller_id, source=source, day=d, complete=note is None, note=note, updated_at=t))


async def _state(session, seller_id: int, source: str) -> SourceState:
    row = await session.get(SourceState, (seller_id, source))
    if row is None:
        row = SourceState(seller_id=seller_id, source=source)
        session.add(row)
    return row


async def mark_ok(session, seller_id: int, source: str) -> None:
    row = await _state(session, seller_id, source)
    row.ok_at, row.error, row.error_at = now(), None, None


async def mark_error(session, seller_id: int, source: str, error: str) -> None:
    row = await _state(session, seller_id, source)
    row.error, row.error_at = (error or "")[:500], now()


async def states(session, seller_id: int) -> dict[str, dict]:
    return {r.source: {"ok_at": r.ok_at, "error": r.error, "error_at": r.error_at} for r in (await session.scalars(
        select(SourceState).where(SourceState.seller_id == seller_id))).all()}


async def known_days(session, seller_id: int, source: str, start: str, end: str) -> tuple[set[str], dict[str, str]]:
    """(полные дни, {неполный день: причина}) за период. Дни без отметки — не загружены."""
    wanted = day_range(start, end)
    rows = {r.day: r for r in (await session.scalars(select(DataDay).where(
        DataDay.seller_id == seller_id, DataDay.source == source))).all()}
    legacy_from = None
    model = {"sales": SaleDay, "ads": AdDay}.get(source)
    if model is not None:  # история, собранная до появления отметок, остаётся известной до первой отметки
        first_mark = min(rows, default=None)
        first = await session.scalar(select(model.day).where(model.seller_id == seller_id).order_by(model.day).limit(1))
        if first is not None and (first_mark is None or first < first_mark):
            last = await session.scalar(select(model.day).where(model.seller_id == seller_id).order_by(model.day.desc()).limit(1))
            legacy_from = (first, first_mark or (date.fromisoformat(last) + timedelta(days=1)).isoformat())
    known, gaps = set(), {}
    for d in wanted:
        r = rows.get(d)
        if r is not None:
            if r.complete:
                known.add(d)
            else:
                gaps[d] = r.note or "ответ неполный"
        elif legacy_from and legacy_from[0] <= d < legacy_from[1]:
            known.add(d)
        else:
            gaps[d] = "не загружено"
    return known, gaps


def gap_text(gaps: dict[str, str]) -> str:
    """Короткая причина для человека: сколько дней и почему."""
    if not gaps:
        return ""
    by: dict[str, list[str]] = {}
    for d in sorted(gaps):
        by.setdefault(gaps[d], []).append(d)
    f = lambda d: f"{d[8:10]}.{d[5:7]}"  # noqa: E731
    return "; ".join(f"{why}: {f(ds[0])}" + (f"–{f(ds[-1])}" if len(ds) > 1 else "") + (f" ({len(ds)} дн.)" if len(ds) > 1 else "")
                     for why, ds in by.items())


def age_hours(t: Optional[datetime]) -> Optional[float]:
    if t is None:
        return None
    from datetime import timezone
    t = t if t.tzinfo else t.replace(tzinfo=timezone.utc)
    return (now() - t).total_seconds() / 3600
