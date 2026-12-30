"""История рекламы: по кампании, товару и дню (AdCampaignDay); AdDay — производный итог по товару и дню.

AdDay = сумма по кампаниям + остаток старого агрегата, который ещё не объяснён кампаниями (кампании, ушедшие из
списка активных, например 9 → 7, и дни до перехода). Остаток считается от снимка AdLegacyDay, поэтому повтор
импорта не удваивает и не обнуляет: итог = max(старый агрегат, сумма по кампаниям) по каждому полю.
Полнота по дням (какие дни WB отдал целиком) — в coverage.py: пропуск кампании в ответе помечает её дни.
"""
from datetime import date, timedelta
from typing import Any, Iterable

from sqlalchemy import delete, inspect, select, text

from . import coverage, parsing
from .models import AdCampaignDay, AdDay, AdGap, AdLegacyDay, DataDay

FIELDS = ("spend", "views", "clicks", "orders", "atbs", "order_sum")
BACKFILL_DAYS = 180   # 90 дней периода и 90 дней сравнения
WINDOW = 31           # больше WB за один запрос не отдаёт
CAMPAIGN_GAP = "WB не прислал статистику кампании "


async def store(session, seller_id: int, raw: Any, asked: Iterable[int], active: Iterable[int],
                begin: str, end: str, today: str, backfill: bool = False) -> dict[str, str]:
    """Записать ответ fullstats за [begin, end] и отметить полноту дней. Возвращает неполные дни {день: причина}.

    Пропуск запоминается по паре (кампания, день) в AdGap и снимается только записью именно этого дня в ответе
    (явный ноль подтверждает, кампания в ответе без этого дня — нет):
    повторная неполная загрузка, смена статуса или пропажа кампании из списка не делают день полным.
    Расход, уже известный по (кампании, товару, дню) и не пришедший в ответе, сохраняется, а день — неполный."""
    days = coverage.day_range(begin, end)
    parsed = {k: v for k, v in parsing.ad_campaign_days(raw).items() if begin <= k[2] <= end}
    stored = (await session.execute(select(AdCampaignDay.advert_id, AdCampaignDay.nm_id, AdCampaignDay.day,
                                           AdCampaignDay.spend).where(
        AdCampaignDay.seller_id == seller_id, AdCampaignDay.day >= begin, AdCampaignDay.day <= end))).all()
    await import_campaign_days(session, seller_id, parsed)
    answered = {int(adv["advertId"]) for adv in raw or [] if adv.get("advertId") is not None}
    missing = set(asked) - answered

    owed = await owed_pairs(session, seller_id, begin, end)
    new: set = set()
    if backfill:
        # По прошлому окну пропуск кампании не отличить от «расхода не было»: дни не считаем полными.
        new = {(d, adv) for adv in missing for d in days}
    else:
        last_known: dict = {}
        for adv, _, day, _ in stored:
            last_known[adv] = max(day, last_known.get(adv, day))
        for adv in missing:
            # кампания, о расходе которой мы ничего не знаем и которая не активна, пробелом не считается
            if adv not in last_known and adv not in set(active):
                continue
            new |= {(d, adv) for d in coverage.day_range(last_known.get(adv, begin), end)}  # последний известный день мог быть неполным
    # кампания в ответе есть, а ранее известного расхода дня в нём нет — ответ по этому дню неполный
    lost = {(day, adv) for adv, nm, day, spend in stored if adv in answered and spend and (adv, nm, day) not in parsed}
    owed = (owed - parsing.ad_confirmed_days(raw)) | new | lost

    await session.execute(delete(AdGap).where(AdGap.seller_id == seller_id, AdGap.day >= begin, AdGap.day <= end))
    session.add_all([AdGap(seller_id=seller_id, advert_id=a, day=d) for d, a in owed])

    gaps: dict[str, str] = {}
    if backfill and missing:
        gaps = {d: f"WB не прислал статистику части кампаний ({len(missing)})" for d in days}
    for d, adv in sorted(owed):
        gaps.setdefault(d, f"{CAMPAIGN_GAP}{adv}")
    await coverage.mark_days(session, seller_id, "ads", days, today, gaps)
    return gaps


async def owed_on(session, seller_id: int, day: str) -> set[int]:
    """Кампании, по которым за этот день остался незакрытый пропуск."""
    return set((await session.scalars(select(AdGap.advert_id).where(
        AdGap.seller_id == seller_id, AdGap.day == day))).all())


async def owed_pairs(session, seller_id: int, begin: str, end: str) -> set:
    """Незакрытые пропуски {(день, кампания)}: из AdGap и из отметок дней, сделанных до появления AdGap."""
    owed = {(r.day, r.advert_id) for r in (await session.scalars(select(AdGap).where(
        AdGap.seller_id == seller_id, AdGap.day >= begin, AdGap.day <= end))).all()}
    for r in (await session.scalars(select(DataDay).where(
            DataDay.seller_id == seller_id, DataDay.source == "ads", DataDay.complete.is_(False),
            DataDay.day >= begin, DataDay.day <= end))).all():
        adv = (r.note or "").removeprefix(CAMPAIGN_GAP)
        if adv != r.note and adv.isdigit():
            owed.add((r.day, int(adv)))
    return owed


def backfill_window(oldest: str, today: str):
    """Следующее окно истории назад от самого раннего загруженного дня или None, если хватает."""
    limit = date.fromisoformat(today) - timedelta(days=BACKFILL_DAYS)
    end = date.fromisoformat(oldest) - timedelta(days=1)
    if end < limit:
        return None
    return max(limit, end - timedelta(days=WINDOW - 1)).isoformat(), end.isoformat()


async def import_campaign_days(session, seller_id: int, parsed: dict) -> int:
    """Upsert строк кампаний из parsing.ad_campaign_days и пересчёт AdDay только для затронутых (товар, день)."""
    if not parsed:
        return 0
    days = sorted({k[2] for k in parsed})
    existing = {(r.advert_id, r.nm_id, r.day): r for r in (await session.scalars(select(AdCampaignDay).where(
        AdCampaignDay.seller_id == seller_id, AdCampaignDay.day.in_(days)))).all()}
    for (aid, nm, day), x in parsed.items():
        row = existing.get((aid, nm, day))
        if row is None:
            row = AdCampaignDay(seller_id=seller_id, advert_id=aid, nm_id=nm, day=day)
            session.add(row)
            existing[(aid, nm, day)] = row
        for f in FIELDS:
            setattr(row, f, x[f])
    await session.flush()
    await rebuild_ad_days(session, seller_id, {(nm, day) for (_, nm, day) in parsed})
    return len(parsed)


async def rebuild_ad_days(session, seller_id: int, keys: set) -> None:
    days = sorted({d for _, d in keys})
    sums: dict = {}
    for r in (await session.scalars(select(AdCampaignDay).where(
            AdCampaignDay.seller_id == seller_id, AdCampaignDay.day.in_(days)))).all():
        if (r.nm_id, r.day) in keys:
            a = sums.setdefault((r.nm_id, r.day), {f: 0 for f in FIELDS})
            for f in FIELDS:
                a[f] += getattr(r, f) or 0
    legacy = {(r.nm_id, r.day): r for r in (await session.scalars(select(AdLegacyDay).where(
        AdLegacyDay.seller_id == seller_id, AdLegacyDay.day.in_(days)))).all()}
    cur = {(r.nm_id, r.day): r for r in (await session.scalars(select(AdDay).where(
        AdDay.seller_id == seller_id, AdDay.day.in_(days)))).all()}
    for key, agg in sums.items():
        lg = legacy.get(key)
        row = cur.get(key)
        if row is None:
            row = AdDay(seller_id=seller_id, nm_id=key[0], day=key[1])
            session.add(row)
        for f in FIELDS:
            setattr(row, f, max(agg[f], (getattr(lg, f) or 0) if lg else 0))


def snapshot_legacy_ad_days(conn) -> None:
    """Однократно при обновлении: копия старых агрегатов. Повтор безопасен (только пока нет ни снимка, ни кампаний)."""
    names = set(inspect(conn).get_table_names())
    if not {"ad_days", "ad_days_legacy", "ad_campaign_days"} <= names:
        return
    if conn.execute(text("SELECT 1 FROM ad_days_legacy LIMIT 1")).first() or \
            conn.execute(text("SELECT 1 FROM ad_campaign_days LIMIT 1")).first():
        return
    cols = "seller_id, nm_id, day, spend, views, clicks, orders, atbs, order_sum"
    conn.execute(text(f"INSERT INTO ad_days_legacy ({cols}) SELECT {cols} FROM ("
                      f"SELECT seller_id, nm_id, day, SUM(spend) spend, SUM(views) views, SUM(clicks) clicks, "
                      f"SUM(orders) orders, SUM(atbs) atbs, SUM(order_sum) order_sum FROM ad_days "
                      f"GROUP BY seller_id, nm_id, day) t"))


def rollback_ad_history(conn) -> None:
    """Возвращает старые агрегаты ad_days из снимка (значения не меньше накопленных) и убирает новые таблицы."""
    names = set(inspect(conn).get_table_names())
    if "ad_days_legacy" in names:
        for r in conn.execute(text("SELECT seller_id, nm_id, day, spend, views, clicks, orders, atbs, order_sum "
                                   "FROM ad_days_legacy")).mappings().all():
            cur = conn.execute(text("SELECT id FROM ad_days WHERE seller_id=:seller_id AND nm_id=:nm_id AND day=:day"),
                               dict(r)).first()
            if cur is None:
                conn.execute(text("INSERT INTO ad_days (seller_id, nm_id, day, spend, views, clicks, orders, atbs, order_sum) "
                                  "VALUES (:seller_id, :nm_id, :day, :spend, :views, :clicks, :orders, :atbs, :order_sum)"), dict(r))
            else:
                conn.execute(text("UPDATE ad_days SET spend=MAX(spend, :spend), views=MAX(views, :views), "
                                  "clicks=MAX(clicks, :clicks), orders=MAX(orders, :orders), atbs=MAX(atbs, :atbs), "
                                  "order_sum=MAX(order_sum, :order_sum) WHERE id=:i"), {**dict(r), "i": cur[0]})
    conn.execute(text("DROP TABLE IF EXISTS ad_campaign_days"))
    conn.execute(text("DROP TABLE IF EXISTS ad_days_legacy"))
    conn.execute(text("DROP TABLE IF EXISTS ad_gaps"))
    conn.execute(text("DROP TABLE IF EXISTS ad_retries"))
