"""Повторная догрузка незакрытых пропусков прошлой рекламы (agents-hq#386).

Дни моложе окна основной синхронизации перечитываются каждым проходом сами. Пропуски старше (AdGap) спрашиваются
здесь: не больше одного запроса за проход (до 31 дня и 50 кампаний), не старше BACKFILL_DAYS, с растущей паузой
после неудачи. Счётчики попыток лежат в базе и переживают перезапуск. Пропуск снимается только записью именно
этой кампании за именно этот день; прочие дни из ответа не записываются."""
import logging
from datetime import date, timedelta
from typing import NamedTuple, Optional

from sqlalchemy import delete, select

from . import ad_history, coverage, parsing
from .models import AdCampaignDay, AdGap, AdRetry, DataDay, now
from .wb_client import WBWait

log = logging.getLogger(__name__)

MAX_CAMPAIGNS = 50                  # один запрос fullstats
FIRST_PAUSE = 6 * 3600              # дальше пауза удваивается
MAX_PAUSE = 7 * 24 * 3600           # на пару (кампания, день) — около 30 попыток за все 180 дней


class Fetched(NamedTuple):
    pairs: set      # {(день, кампания)} — что спрашивали
    raw: list       # ответ WB; пустой, если запрос не удался


async def fetch(session, seller_id: int, client, main_begin: str, today: str) -> Optional[Fetched]:
    """Выбрать созревшие пропуски старше main_begin и спросить WB. В базу не пишет: пока ждём сеть,
    SQLite не должен держать блокировку записи. Сбой не мешает основной синхронизации."""
    limit = (date.fromisoformat(today) - timedelta(days=ad_history.BACKFILL_DAYS)).isoformat()
    gaps = (await session.scalars(select(AdGap).where(
        AdGap.seller_id == seller_id, AdGap.day >= limit, AdGap.day < main_begin))).all()
    if not gaps:
        return None
    state = {(r.day, r.advert_id): r for r in (await session.scalars(select(AdRetry).where(
        AdRetry.seller_id == seller_id))).all()}
    t = now().timestamp()
    due = []  # (попыток, когда созрел, день, кампания): реже спрошенные и дольше ждущие — первыми
    for g in gaps:
        s = state.get((g.day, g.advert_id))
        if s is None or s.next_at <= t:
            due.append((s.tries if s else 0, s.next_at if s else 0.0, g.day, g.advert_id))
    if not due:
        return None
    due.sort()
    begin = due[0][2]
    last = (date.fromisoformat(begin) + timedelta(days=ad_history.WINDOW - 1)).isoformat()
    window = [(day, adv) for _, _, day, adv in due if begin <= day <= last]
    ids = list(dict.fromkeys(adv for _, adv in window))[:MAX_CAMPAIGNS]
    pairs = {(day, adv) for day, adv in window if adv in ids}
    try:
        raw = await client.fullstats(sorted(ids), begin, max(day for day, _ in pairs)) or []
        parsing.ad_campaign_days(raw), parsing.ad_confirmed_days(raw)  # кривой ответ — тоже неудачная попытка
    except WBWait:  # запрос не отправлялся: попыткой не считается
        return None
    except Exception as e:
        log.warning("повтор истории рекламы, seller %s: %s", seller_id, e)
        raw = []
    return Fetched(pairs, raw)


async def apply(session, seller_id: int, got: Optional[Fetched], today: str) -> None:
    """Записать только подтверждённые пары, снять их пропуски, остальным отложить следующую попытку."""
    limit = (date.fromisoformat(today) - timedelta(days=ad_history.BACKFILL_DAYS)).isoformat()
    await session.execute(delete(AdRetry).where(AdRetry.seller_id == seller_id, AdRetry.day < limit))
    if got is None:
        return
    owed = {(r.day, r.advert_id) for r in (await session.scalars(select(AdGap).where(
        AdGap.seller_id == seller_id))).all()}
    wanted = got.pairs & owed
    parsed = {k: v for k, v in parsing.ad_campaign_days(got.raw).items() if (k[2], k[0]) in wanted}
    known = (await session.execute(select(AdCampaignDay.advert_id, AdCampaignDay.nm_id, AdCampaignDay.day).where(
        AdCampaignDay.seller_id == seller_id, AdCampaignDay.spend > 0,
        AdCampaignDay.day.in_(sorted({d for d, _ in wanted}))))).all()
    await ad_history.import_campaign_days(session, seller_id, parsed)
    answered = parsing.ad_confirmed_days(got.raw) & wanted
    # день кампании пришёл без товара с уже известным расходом — ответ неполный, пропуск остаётся
    closed = answered - {(day, adv) for adv, nm, day in known if (adv, nm, day) not in parsed}

    state = {(r.day, r.advert_id): r for r in (await session.scalars(select(AdRetry).where(
        AdRetry.seller_id == seller_id))).all()}
    t = now().timestamp()
    for day, adv in wanted:
        row = state.get((day, adv))
        if (day, adv) in closed:
            await session.execute(delete(AdGap).where(
                AdGap.seller_id == seller_id, AdGap.day == day, AdGap.advert_id == adv))
            if row:
                await session.delete(row)
            continue
        if row is None:
            row = AdRetry(seller_id=seller_id, advert_id=adv, day=day, tries=0)
            session.add(row)
        row.tries += 1
        row.next_at = t + min(MAX_PAUSE, FIRST_PAUSE * 2 ** min(row.tries - 1, 10))

    days = sorted({d for d, _ in closed})
    if not days:
        return
    left: dict = {}
    for day, adv in sorted(owed - closed):
        left.setdefault(day, f"{ad_history.CAMPAIGN_GAP}{adv}")
    # дни без отметки не заводим: пропуск без отметки дня ничего не говорит о его загрузке
    marked = (await session.scalars(select(DataDay.day).where(
        DataDay.seller_id == seller_id, DataDay.source == "ads", DataDay.day.in_(days)))).all()
    await coverage.mark_days(session, seller_id, "ads", marked, today, {d: left[d] for d in marked if d in left})
