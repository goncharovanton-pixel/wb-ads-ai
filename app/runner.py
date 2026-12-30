"""Цикл работы: собрать данные из кабинета -> посчитать ставки -> предложить или применить."""
import asyncio
import dataclasses
import logging
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError

from . import ad_history, ad_retry, coverage, dayspend
from . import engine as eng
from . import parsing
from .bidcheck import check_bid
from .config import settings
from .crypto import decrypt
from .db import Session
from .models import AppSetting, BidChange, CapPause, Cluster, Decision, Item, Product, RuleRow, Seller, now, served
from .wb_client import ADVERTS_BATCH, WBClient, WBError, WBLimited, WBNetworkError, WBWait

log = logging.getLogger("runner")
RULE_FIELDS = [f.name for f in dataclasses.fields(eng.Rule)]
AD_HISTORY_DAYS = 30
OLDER_TRIES = 3        # неудач подряд, после которых старое окно откладывается в повторную догрузку
OLDER_PAUSE = 3600     # с: пауза после первой неудачи, дальше удваивается
MSK = ZoneInfo("Europe/Moscow")  # сутки, дневной бюджет и статистика WB — по Москве
# Тяжёлая синхронизация, быстрый цикл ставок и кнопка «Обновить» не должны идти одновременно:
# каждая пересобирает строки кампаний.
LOCK = asyncio.Lock()
EXTERNAL = "Ставку поменяли вне сервиса: в кабинете WB или другим сервисом"
# Автопилот не меняет ставку позиции чаще, чем раз в MIN_GAP минут: статистика окна обновляется раз в
# полчаса, и иначе правило «снижаем на шаг» сработало бы несколько раз на одних и тех же цифрах.
MIN_GAP_MIN = 60
# Ставку поменяли руками (в кабинете WB или другим сервисом) — не трогаем позицию столько часов.
EXTERNAL_FREEZE_H = 6
# Список кампаний у WB под жёстким лимитом (12.2026: X-Ratelimit-Limit 1, второй запрос в течение часа —
# запрет почти на час). Окно ведёт wb_client (MIN_GAP, переживает перезапуск): за раз — одна порция до 50
# кампаний, остальное время все циклы работают по сохранённым ставкам. Порции: новые, активные, затем
# приостановленные по кругу.
PAUSED_RESERVE = 10  # одна из скольких позиций порции остаётся приостановленным, даже если активных больше порции
WINDOW_STATS = ("views", "clicks", "orders", "spend", "revenue")
BID_STALE_H = 6      # ставка не подтверждена WB дольше — не повышаем: в кабинете она уже может быть другой


def advert_batch(statuses: dict[int, int], known: set[int], size: int = ADVERTS_BATCH, turn: int = 0,
                 fresh: dict = None) -> list[int]:
    """Какие кампании спросить у WB в этот раз: новые (их ещё нет в базе), затем активные, остаток —
    приостановленные. fresh {кампания: когда WB прислал ставку} — внутри группы первыми идут самые давние,
    поэтому за несколько окон проходят все, сколько бы их ни было, и после перезапуска очередь не сбивается.
    Без fresh — прежний порядок по номеру (turn сдвигает круг приостановленных)."""
    if fresh is not None:
        old = datetime(1970, 1, 1, tzinfo=timezone.utc)
        by_age = lambda ids: sorted(ids, key=lambda a: (_aware(fresh.get(a)) or old, a))  # noqa: E731
        new = sorted(a for a in statuses if a not in known)[:size]
        active = by_age(a for a, st in statuses.items() if st == 9 and a in known)
        paused = by_age(a for a, st in statuses.items() if st != 9 and a in known)
        room = size - len(new)
        keep = min(len(paused), room // PAUSED_RESERVE) if len(active) >= room else 0
        head = active[:room - keep]
        return new + head + paused[:room - len(head)]
    new = sorted(a for a in statuses if a not in known)
    active = sorted(a for a, st in statuses.items() if st == 9 and a in known)
    paused = sorted(a for a, st in statuses.items() if st != 9 and a in known)
    if paused:
        k = turn % len(paused)
        paused = paused[k:] + paused[:k]
    return (new + active + paused)[:size]


def _item_row(i) -> dict:
    return {k: getattr(i, k) for k in ("advert_id", "name", "status", "bid_type", "payment_type", "nm_id", "placement", "bid")}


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
        await session.commit()  # не flush: незакрытая запись заперла бы SQLite на всё время ответа ИИ
    return rule


async def distrust_snapshot(session, seller_id: int) -> None:
    """Сбор статистики упал: прежние цифры остаются, но подтверждёнными не считаются — повышения, пополнения
    и запуск по ним запрещены, а уже предложенные повышения снимаются. Следующий полный ответ снимает пометку."""
    await session.execute(update(Item).where(Item.seller_id == seller_id, Item.status.in_(dayspend.LIVE_STATUSES))
                          .values(stats_partial=True))
    await session.execute(delete(Decision).where(Decision.seller_id == seller_id, Decision.status == "proposed",
                                                 Decision.new_bid > Decision.old_bid))
    await session.commit()


async def sync_seller(session, seller: Seller) -> int:
    """Тянет кампании, ставки, минимальные ставки и статистику. Возвращает число строк."""
    client = WBClient(decrypt(seller.token_enc), seller.id)
    rule = await get_rule(session, seller.id)

    end = msk_now().date()
    count = await client.campaigns_count()
    statuses = parsing.campaign_statuses(count)
    stored = (await session.scalars(select(Item).where(Item.seller_id == seller.id))).all()
    known = {i.advert_id for i in stored}
    fresh_at: dict = {}  # самая давняя ставка кампании: её и спрашиваем первой
    for i in stored:
        a, b = fresh_at.get(i.advert_id, i.bid_at), i.bid_at
        fresh_at[i.advert_id] = None if a is None or b is None else min(_aware(a), _aware(b))
    batch = advert_batch(statuses, known, fresh=fresh_at)
    fresh = []
    if batch:
        try:
            fresh = parsing.adverts(await client.adverts(batch))
        except WBWait:  # окно WB не открылось: ставки — по сохранённым, статус — из счётчика кампаний
            batch = []
        except WBError as e:  # WB ограничил список кампаний — тоже работаем по сохранённым (уведомление — из запрета)
            log.warning("adverts, seller %s: %s", seller.id, e)
            batch = []
    got = {r["advert_id"] for r in fresh}
    rows = fresh + [dict(_item_row(i), status=statuses[i.advert_id]) for i in stored
                    if i.advert_id in statuses and i.advert_id not in got]

    # все запросы к WB — до первой записи в базу: SQLite не держит блокировку записи во время сети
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

    stats, answered = {}, set()
    history_from = (end - timedelta(days=AD_HISTORY_DAYS - 1)).isoformat()
    finished = parsing.finished_campaigns(count, history_from)  # потраченное завершёнными остаётся в истории
    advert_ids = sorted({r["advert_id"] for r in rows} | set(statuses) | set(finished))
    days = max(1, min(31, rule.window_days))
    begin = end - timedelta(days=days - 1)
    history_begin = end - timedelta(days=AD_HISTORY_DAYS - 1)  # 30 дней — для прибыли за месяц
    main_begin = min(begin, history_begin).isoformat()  # это окно перечитывается каждым проходом
    if advert_ids:
        raw = await client.fullstats(advert_ids, main_begin, end.isoformat())
        stats = parsing.fullstats(raw, today=end.isoformat(), since=begin.isoformat())
        answered = {a.get("advertId") for a in raw or []}
    # старые пропуски спрашиваем и когда кампаний в списке уже нет; все запросы — до записи в базу
    retried = await ad_retry.fetch(session, seller.id, client, main_begin, end.isoformat())
    if advert_ids:
        # история по кампании/товару/дню: только upsert пришедших ключей — неполный ответ и смена статуса 9 → 7 не обнуляют
        past = await _older_stats(session, seller.id, client, count, statuses, end.isoformat())
        await ad_history.store(session, seller.id, raw, advert_ids, [a for a, st in statuses.items() if st == 9],
                              main_begin, end.isoformat(), end.isoformat())
        if past:
            await ad_history.store(session, seller.id, past[0], past[3], [], past[1], past[2], end.isoformat(), backfill=True)
    else:  # рекламы нет вовсе — это подтверждённый ноль, а не пропуск; прежние незакрытые пропуски остаются
        await ad_history.store(session, seller.id, [], [], [], history_from, end.isoformat(), end.isoformat())
    await ad_retry.apply(session, seller.id, retried, end.isoformat())
    await coverage.mark_ok(session, seller.id, "ads")
    # пропуск за сегодня: расход кампании не подтверждён, повышения, пополнения и запуск по ней не выполняются
    owed_today = await ad_history.owed_on(session, seller.id, end.isoformat())
    silent_today = owed_today - {a for d, a in parsing.ad_confirmed_days(raw if advert_ids else []) if d == end.isoformat()}

    old_items = (await session.scalars(select(Item).where(Item.seller_id == seller.id))).all()
    old_bids = {(i.advert_id, i.nm_id, i.placement): i.bid for i in old_items}
    # ранее известный расход за сутки: пересоздание строк не должно его стирать (частичный ответ WB)
    old_spend = {(i.advert_id, i.nm_id): (i.spend_today, i.spend_day, i.spend_at) for i in old_items
                 if i.spend_today is not None and i.spend_day == end.isoformat()}
    stamp = now()
    old_stats = {(i.advert_id, i.nm_id): {k: getattr(i, k) for k in WINDOW_STATS} for i in old_items}
    old_partial = {(i.advert_id, i.nm_id) for i in old_items if i.stats_partial}
    old_at = {(i.advert_id, i.nm_id, i.placement): i.bid_at for i in old_items}
    _note_external(session, seller.id, old_bids, rows)
    await session.execute(delete(Item).where(Item.seller_id == seller.id))
    for r in rows:
        key = (r["advert_id"], r["nm_id"])
        st = stats.get(key, {})
        had = key in old_spend or bool((old_stats.get(key) or {}).get("views"))
        lost_today = key not in stats and bool(old_spend.get(key, (0,))[0])  # расход за сегодня был, а в ответе товара нет
        partial = lost_today or (r["advert_id"] not in answered and (had or key in old_partial))
        if partial:  # кампании или товара нет в ответе: прежние цифры окна не обнуляем
            st = old_stats.get(key) or st
        # записи за сегодня нет, а пропуск не закрыт: ноль из ответа по другим дням — не расход за сегодня
        row_today = None if r["advert_id"] in silent_today else stats.get(key)
        spend_t = dayspend.carry_spend(*old_spend.get((r["advert_id"], r["nm_id"]), (None, None, None)),
                                       row_today, end.isoformat(), stamp)
        session.add(Item(seller_id=seller.id, **r, stats_partial=partial or r["advert_id"] in owed_today,
                         min_bid=floors.get((r["advert_id"], r["nm_id"], r["placement"])),
                         bid_at=stamp if r["advert_id"] in got else old_at.get((r["advert_id"], r["nm_id"], r["placement"])),
                         views=st.get("views", 0), clicks=st.get("clicks", 0),
                         orders=st.get("orders", 0), spend=st.get("spend", 0.0),
                         revenue=st.get("revenue", 0.0),
                         # кампании нет в ответе WB — расход неизвестен (None) или прежний за эти сутки, но не ноль
                         spend_today=spend_t[0], spend_day=spend_t[1], spend_at=spend_t[2]))
    seller.last_sync = now()
    seller.last_error = None
    await session.commit()
    return len(rows)


async def _older_stats(session, seller_id: int, client, count: dict, statuses: dict, today: str):
    """Одно окно истории рекламы назад за проход, пока не наберётся период с сравнением. Сбой не мешает циклу.
    Окно, не полученное OLDER_TRIES раза подряд (с паузами), записывается пропуском: история идёт дальше,
    а пропуск догружает ad_retry. Счётчик лежит в базе; ожидание по лимиту WB неудачей не считается."""
    key = f"ads_history:{seller_id}"
    mark = await session.get(AppSetting, key)
    oldest = mark.value if mark and mark.value else (date.fromisoformat(today) - timedelta(days=AD_HISTORY_DAYS - 1)).isoformat()
    win = ad_history.backfill_window(oldest, today)
    if win is None:
        return None
    ids = sorted(set(statuses) | set(parsing.finished_campaigns(count, win[0])))
    fail = await session.get(AppSetting, f"ads_history_fail:{seller_id}")
    tries, _, next_at = (fail.value if fail else "0:0").partition(":")
    if now().timestamp() < float(next_at):
        return None
    try:
        raw = await client.fullstats(ids, *win) or []
        parsing.ad_campaign_days(raw), parsing.ad_confirmed_days(raw)  # кривой ответ — тоже неудача
    except (WBWait, WBLimited):
        return None
    except Exception as e:
        log.warning("история рекламы, seller %s: %s", seller_id, e)
        tries = int(tries) + 1
        if tries < OLDER_TRIES:
            if fail is None:
                fail = AppSetting(key=f"ads_history_fail:{seller_id}")
                session.add(fail)
            fail.value = f"{tries}:{now().timestamp() + OLDER_PAUSE * 2 ** (tries - 1)}"
            return None
        raw = []  # дни окна помечаются неполными по всем запрошенным кампаниям
    if fail is not None:
        await session.delete(fail)
    if mark is None:
        mark = AppSetting(key=key)
        session.add(mark)
    mark.value = win[0]
    return raw, win[0], win[1], ids


async def apply_decision(session, seller: Seller, d: Decision, source: str = "user", user: str = None):
    """Отправляет ставку в WB. Единственный путь записи ставок: ручной, автоматический, повтор и откат
    проходят финальную проверку bidcheck.check_bid по свежим данным из базы; при отказе в WB ничего не уходит.
    source: user — по кнопке, auto — автопилот (для истории ставок)."""
    it = await session.scalar(select(Item).where(
        Item.seller_id == seller.id, Item.advert_id == d.advert_id,
        Item.nm_id == d.nm_id, Item.placement == d.placement))
    row = await get_rule(session, seller.id)
    prod = await session.scalar(select(Product).where(Product.seller_id == seller.id, Product.nm_id == d.nm_id))
    allowed = True
    if source == "auto":  # автопилот — только если владелец отдал управление и включил ИИ у товара
        allowed = bool(seller.autopilot and prod is not None and prod.ai_enabled)
    created = d.created_at
    age = (now() - _aware(created)).total_seconds() / 60 if created is not None else 0.0
    v = check_bid(payment_type=d.payment_type, current_bid=it.bid if it else None, advice_old_bid=d.old_bid,
                  new_bid=d.new_bid, min_bid=it.min_bid if it else None, max_cpm=row.max_cpm, max_cpc=row.max_cpc,
                  halted=bool(seller.halted), dry_run=settings.dry_run, allowed=allowed,
                  status=d.status, advice_age_min=max(0.0, age))
    if not v.ok:
        if v.code == "repeat":  # уже обработанное решение не трогаем
            return
        if d.status in (None, "proposed"):
            d.status = "rejected" if v.code in ("stale", "old", "noop") else "failed"
        d.error = f"Отказ финальной проверки: {v.reason}"[:500]
        return
    if d.new_bid > it.bid:
        ds = dayspend.day_spend((await session.scalars(select(Item).where(Item.seller_id == seller.id))).all(),
                                msk_now().date().isoformat())
        why = ds.blocks_raise(d.nm_id, seller.daily_cap)
        if why:
            d.status, d.error = "rejected", f"Отказ финальной проверки: не повышаем — {why}"[:500]
            return
    client = WBClient(decrypt(seller.token_enc), seller.id)
    try:
        await client.set_bid(d.advert_id, d.nm_id, d.placement, d.new_bid)
    except Exception as e:
        d.status, d.error = "failed", str(e)[:500]
        return
    d.status, d.error = "applied", None
    session.add(BidChange(seller_id=seller.id, advert_id=d.advert_id, nm_id=d.nm_id, placement=d.placement,
                          old_bid=d.old_bid, new_bid=d.new_bid, source=source, reason=d.reason, user=user))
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

    # расход за сутки МСК: все статусы кампаний (пауза тоже тратила), одна запись на (кампания, товар),
    # без свежего значения за эти сутки расход неизвестен
    all_items = (await session.scalars(select(Item).where(Item.seller_id == seller.id))).all()
    ds = dayspend.day_spend(all_items, msk_now().date().isoformat())
    spent_today, unknown = ds.by_nm, ds.unknown_nm
    cabinet_spent = ds.cabinet
    over_cap = eng.over_limit(cabinet_spent, seller.daily_cap)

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

        urgent = False  # снижение ради денег: идёт в обход паузы между изменениями
        if over_cap:
            res = eng.Result(floor if it.bid > floor else None,
                             f"Потолок расхода кабинета: потрачено {cabinet_spent:.0f} из {seller.daily_cap:g} ₽ за сутки — ставка на минимум")
            urgent = True
        elif budget and eng.over_limit(spent_today.get(it.nm_id, 0.0), budget):  # жёсткий лимит: известной части достаточно
            urgent = True
            from . import notify
            name = (p.vendor_code or str(it.nm_id)) if p else str(it.nm_id)
            await notify.send(f"💸 Дневной бюджет товара {name} исчерпан: {spent_today[it.nm_id]:.0f} из {budget:g} ₽ — ставки на минимум до конца суток",
                              seller=seller, key=f"budget:{seller.id}:{it.nm_id}:{t.date()}", window=86400)
            res = eng.pace(it.payment_type, it.bid, it.min_bid, r, budget, spent_today[it.nm_id], share)
        elif budget and it.nm_id in unknown:
            res = eng.Result(None, "WB не прислал расход за эти сутки — темп и лимит бюджета не считаем, ставку не трогаем")
        elif low_stock:
            res = econ
        elif it.placement != "combined" and it.placement in ("search", "recommendations") \
                and (it.nm_id, it.placement) in orders_by_zone and eng.idle_zone(st, other, r):
            res = eng.Result(floor if it.bid > floor else None,
                             f"{ZONE_NAMES[it.placement]}: {st.clicks} кликов без заказов, а в другой зоне "
                             f"{other} заказов — ставка на минимум, бюджет уйдёт туда, где покупают")
        elif budget and (econ.new_bid is not None and econ.new_bid < it.bid
                         or (econ.new_bid is None and econ.reason.startswith("Минимальная ставка WB"))):
            # экономика (убыточность, нет заказов при кликах, конфликт лимитов) важнее темпа бюджета:
            # расход бюджета не отменяет снижение и не даёт поднимать ставку вслепую
            res = econ
            urgent = econ.new_bid is not None
        elif budget:
            ceiling = econ.target if st.orders else None  # без заказов экономика ставку не ограничит
            res = eng.pace(it.payment_type, it.bid, it.min_bid, r, budget,
                           spent_today.get(it.nm_id, 0.0), share, ceiling)
            if ds.lagging:  # статистика отстаёт: реальный расход может быть выше — не повышаем вслепую
                if res.new_bid is not None and res.new_bid > it.bid:
                    res = eng.Result(None, f"Ставку не повышаем: {ds.lag_note()}, фактический расход может быть выше", res.target)
                else:
                    res = dataclasses.replace(res, reason=f"{res.reason} ({ds.lag_note()})")
        else:
            res = econ
        if res.new_bid is not None and res.new_bid > it.bid and ds.blocks_raise(it.nm_id, seller.daily_cap):
            continue  # без подтверждённых данных не повышаем
        if res.new_bid is not None and res.new_bid > it.bid and it.bid_at is not None \
                and now() - _aware(it.bid_at) > timedelta(hours=BID_STALE_H):
            continue  # ставка давно не сверялась с WB: повышать от старой цифры нельзя
        if res.new_bid is None or res.new_bid == it.bid:
            continue
        d = Decision(seller_id=seller.id, advert_id=it.advert_id, nm_id=it.nm_id,
                     placement=it.placement, payment_type=it.payment_type,
                     old_bid=it.bid, new_bid=res.new_bid, reason=res.reason)
        session.add(d)
        created.append((d, urgent and res.new_bid < it.bid))
    await session.flush()

    # автоприменение: сервис не в DRY_RUN, кабинет не остановлен стоп-краном, владелец отдал управление
    # рекламой (кабинет) и включил ИИ у товара; не чаще раза в MIN_GAP_MIN и не после ручной правки
    if not settings.dry_run and seller.autopilot and not seller.halted:
        last = await last_changes(session, seller.id)
        t_now = now()
        for d, urgent in created:
            p = products.get(d.nm_id)
            if not (p and p.ai_enabled):
                continue
            hold = hold_reason(last.get((d.advert_id, d.nm_id, d.placement), {}), t_now, urgent)
            if hold:
                d.reason = f"{d.reason}. Не применено: {hold}"
                continue
            await apply_decision(session, seller, d, source="auto")
    await session.commit()
    return len(created)


async def rollback_plan(session, seller_id: int, at) -> list[dict]:
    """Ставки на момент at по истории: последняя запись до at (new_bid) или, если её нет, первая после (old_bid).
    Возвращает только позиции активных кампаний, где ставка сейчас другая."""
    at = _aware(at)
    items = (await session.scalars(select(Item).where(Item.seller_id == seller_id, Item.status.in_((9, 11))))).all()
    hist: dict = {}
    for c in (await session.scalars(select(BidChange).where(BidChange.seller_id == seller_id)
                                    .order_by(BidChange.created_at))).all():
        hist.setdefault((c.advert_id, c.nm_id, c.placement), []).append(c)
    out = []
    for it in items:
        changes = hist.get((it.advert_id, it.nm_id, it.placement)) or []
        before = [c for c in changes if _aware(c.created_at) <= at]
        after = [c for c in changes if _aware(c.created_at) > at]
        then = before[-1].new_bid if before else (after[0].old_bid if after else None)
        if then is None or abs(then - (it.bid or 0)) < 0.005:
            continue
        out.append({"advert_id": it.advert_id, "nm_id": it.nm_id, "placement": it.placement,
                    "payment_type": it.payment_type, "now": it.bid, "then": then})
    return out


def _aware(t):
    from datetime import timezone
    return t if t is None or t.tzinfo else t.replace(tzinfo=timezone.utc)


async def last_changes(session, seller_id: int) -> dict:
    """Последнее изменение ставки позиции: сервисом/кнопкой и вне сервиса."""
    out: dict = {}
    rows = (await session.execute(
        select(BidChange.advert_id, BidChange.nm_id, BidChange.placement, BidChange.source, func.max(BidChange.created_at))
        .where(BidChange.seller_id == seller_id, BidChange.created_at >= now() - timedelta(hours=EXTERNAL_FREEZE_H))
        .group_by(BidChange.advert_id, BidChange.nm_id, BidChange.placement, BidChange.source))).all()
    for a, nm, z, src, t in rows:
        k = "external" if src == "external" else "ours"
        d = out.setdefault((a, nm, z), {})
        t = _aware(t)
        if d.get(k) is None or t > d[k]:
            d[k] = t
    return out


def hold_reason(last: dict, t_now, urgent: bool) -> str:
    """Почему автопилот сейчас не трогает позицию (пустая строка — можно)."""
    ext = last.get("external")
    if ext and t_now - ext < timedelta(hours=EXTERNAL_FREEZE_H):
        left = EXTERNAL_FREEZE_H * 60 - int((t_now - ext).total_seconds() // 60)
        return f"ставку меняли вручную, позицию не трогаем ещё {left // 60} ч {left % 60} мин"
    ours = last.get("ours")
    if not urgent and ours and t_now - ours < timedelta(minutes=MIN_GAP_MIN):
        left = MIN_GAP_MIN - int((t_now - ours).total_seconds() // 60)
        return f"ставку меняли {MIN_GAP_MIN - left} мин назад, следующее изменение не раньше чем через {left} мин"
    return ""


async def pace_seller(session, seller: Seller) -> int:
    """Быстрый цикл: свежие ставки и расход за сегодня по активным кампаниям, пересчёт ставок.
    Тяжёлую статистику за окно не трогает — её обновляет sync_seller."""
    items = (await session.scalars(select(Item).where(Item.seller_id == seller.id, Item.status == 9))).all()
    ids = sorted({i.advert_id for i in items})
    if not ids:
        return 0
    client = WBClient(decrypt(seller.token_enc), seller.id)
    rows = []
    paused = (await session.scalars(select(Item).where(Item.seller_id == seller.id, Item.status == 11))).all()
    live = list(items) + list(paused)
    fresh_at: dict = {}
    for i in live:
        a, b = fresh_at.get(i.advert_id, i.bid_at), i.bid_at
        fresh_at[i.advert_id] = None if a is None or b is None else min(_aware(a), _aware(b))
    status = {i.advert_id: i.status for i in live}
    try:  # свежие ставки — когда окно WB открыто, иначе по сохранённым; очередь общая с полным циклом
        rows = parsing.adverts(await client.adverts(advert_batch(status, set(status), fresh=fresh_at)))
    except WBWait:
        pass
    by_key = {(i.advert_id, i.nm_id, i.placement): i for i in live}
    _note_external(session, seller.id, {k: i.bid for k, i in by_key.items()}, rows)
    for r in rows:
        it = by_key.get((r["advert_id"], r["nm_id"], r["placement"]))
        if it:
            it.bid, it.status, it.bid_at = r["bid"], r["status"], now()
    today = msk_now().date().isoformat()
    # расход берём и по кампаниям на паузе: они тоже тратили сегодня и входят в дневной лимит
    stat_ids = sorted(set(ids) | {i.advert_id for i in paused})
    seller_id = seller.id
    try:
        raw = await client.fullstats(stat_ids, today, today)
    except WBWait:  # наше окно WB: не сбой, свежесть оценивается по возрасту
        raise
    except Exception:
        await session.rollback()
        await distrust_snapshot(session, seller_id)
        raise
    stats = parsing.fullstats(raw, today=today)
    answered = {a.get("advertId") for a in raw or []}
    stamp = now()
    silent_today = await ad_history.owed_on(session, seller_id, today) - {
        a for d, a in parsing.ad_confirmed_days(raw) if d == today}
    # частичный или пустой ответ WB: кампании без записи не обнуляем — сохраняем известный расход этих суток
    # (с прежним временем) или считаем неизвестным; темп и лимит по неизвестному не считаем
    for it in list(items) + list(paused):
        lost_today = (it.advert_id, it.nm_id) not in stats and it.spend_day == today and bool(it.spend_today)
        it.stats_partial = lost_today or (it.advert_id not in answered and bool(
            it.stats_partial or (it.spend_today is not None and it.spend_day == today)))
        it.stats_partial = it.stats_partial or it.advert_id in silent_today
        it.spend_today, it.spend_day, it.spend_at = dayspend.carry_spend(
            it.spend_today, it.spend_day, it.spend_at, stats.get((it.advert_id, it.nm_id)), today, stamp)
    await session.flush()
    return await decide_seller(session, seller)


async def run_all():
    """Плановый проход по всем кабинетам (WB и Ozon). Ошибка одного кабинета не роняет остальные."""
    async with Session() as session:
        seller_ids = (await session.scalars(select(Seller.id).where(served()))).all()
    for sid in seller_ids:
        await run_seller(sid)


async def run_seller(sid: int):
    """Полный проход по одному кабинету (плановый цикл и первая загрузка нового кабинета)."""
    async with Session() as session:  # Ozon — вне LOCK: долгая первая загрузка не должна задерживать ставки WB
        seller = await session.get(Seller, sid)
        if seller is not None and seller.platform == "ozon":
            from . import ozon_runner
            try:
                await ozon_runner.run_seller(session, seller)
            except Exception:  # сбой одного кабинета не роняет проход по остальным
                log.exception("Ozon, seller %s", sid)
            return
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
                await coverage.mark_error(session, seller.id, "ads", str(e))
                if isinstance(e, WBWait):
                    await session.commit()
                else:
                    await distrust_snapshot(session, seller.id)
            try:
                from . import sales_runner
                await sales_runner.sync_sales(session, seller)
            except Exception as e:
                log.exception("sales, seller %s", sid)
                await session.rollback()
                await session.refresh(seller)  # rollback сбрасывает объект продавца
                await coverage.mark_error(session, seller.id, "sales", str(e))
                await session.commit()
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
            except Exception as e:
                log.exception("finance, seller %s", sid)
                await session.rollback()
                await session.refresh(seller)  # rollback сбрасывает объект продавца
                await coverage.mark_error(session, seller.id, "finance", str(e))
                await session.commit()
            if ads_error:  # остальное собрали — ошибку рекламы показываем в панели
                seller.last_error = ads_error
                await session.commit()
                from . import notify
                await notify.send("⚠️ " + ads_error, seller=seller)
        except Exception as e:
            log.exception("seller %s", sid)
            await session.rollback()
            seller = await session.get(Seller, sid)
            seller.last_error = str(e)[:500]
            await session.commit()


async def cabinet_spend(session, seller_id: int):
    """Расход кабинета на рекламу за сутки МСК, ₽ — по кампаниям во всех статусах;
    None — по какой-то кампании расход не подтверждён (WB не прислал, просрочен или прошлых суток)."""
    items = (await session.scalars(select(Item).where(Item.seller_id == seller_id))).all()
    ds = dayspend.day_spend(items, msk_now().date().isoformat())
    return None if ds.doubt else ds.cabinet


CAP_ATTEMPT_TTL = timedelta(minutes=10)  # «попытка» моложе — её ведёт параллельный цикл
CAP_MAX_ATTEMPTS = 3  # попыток паузы одной кампании за сутки


async def _advert_state(client, advert_id: int):
    """Свежий статус кампании из WB или None — прочитать не удалось. Берём из счётчика кампаний: список кампаний
    WB отдаёт раз в час, и после цикла ставок потолок расхода ждал бы паузы до часа.
    Статус не угадываем по успеху вызова: пауза подтверждена только тем, что WB показывает статус 11."""
    try:
        count = await client.campaigns_count()
    except (WBError, WBNetworkError):
        return None
    return parsing.campaign_statuses(count, statuses=(4, 7, 8, 9, 11)).get(int(advert_id))


async def _resume_capped(session, seller: Seller, client, today: str) -> str:
    """Возобновление: только подтверждённо остановленные САМИМ сервисом кампании прошлых суток и только после
    повторной проверки: полномочия (ИИ товара включён), статус (всё ещё пауза — иначе кто-то уже менял),
    стоп-кран (выше), бюджет и потолок на сегодня. Запись фиксируется до вызова: после сбоя запуск не дублируется."""
    msg = ""
    rows = (await session.scalars(select(CapPause).where(
        CapPause.seller_id == seller.id, CapPause.resumed.is_(False), CapPause.day < today,
        CapPause.state.in_(("confirmed", "resuming"))))).all()
    for cp in rows:
        await session.refresh(cp)  # параллельный цикл мог уже обработать
        if cp.resumed or cp.state not in ("confirmed", "resuming"):
            continue
        status = await _advert_state(client, cp.advert_id)
        nms = {n for n in (await session.scalars(select(Item.nm_id).where(
            Item.seller_id == seller.id, Item.advert_id == cp.advert_id))).all()}
        if status is None:
            continue  # не знаем — не трогаем, повторим в следующем цикле
        if cp.state == "resuming" and status != 11:  # запуск начат до сбоя и уже сработал — повторять нельзя
            cp.state, cp.resumed, cp.error = "resumed", True, None
            cp.updated_at = now()
            await session.commit()
            continue
        if status != 11:  # запущена/изменена вручную или иначе — сервис не при чём, не вмешиваемся
            cp.state, cp.error = "released", f"статус {status}: изменена не сервисом"
            cp.updated_at = now()
            await session.commit()
            continue
        ai = {p.nm_id for p in (await session.scalars(select(Product).where(
            Product.seller_id == seller.id, Product.ai_enabled.is_(True), Product.nm_id.in_(nms or {0})))).all()}
        if not ai:  # полномочия сняты: ИИ товара выключен — кампанию оставляем как есть
            cp.state, cp.error = "released", "ИИ товара выключен: сервис не возобновляет"
            cp.updated_at = now()
            await session.commit()
            continue
        camp = (await session.scalars(select(Item).where(Item.seller_id == seller.id,
                                                         Item.advert_id == cp.advert_id))).all()
        if any(i.stats_partial or dayspend.unconfirmed(i, today) for i in camp):
            continue  # расход кампании не подтверждён (не прислан, просрочен, прошлых суток) — не запускаем
        spent = await cabinet_spend(session, seller.id)
        if seller.daily_cap and (spent is None or spent >= seller.daily_cap):
            continue  # потолок на сегодня уже достигнут или расход неизвестен — ждём
        try:
            budget = (await client.budgets([int(cp.advert_id)])).get(int(cp.advert_id))
        except (WBError, WBNetworkError):
            continue
        if budget is None or budget <= 0:
            cp.error = "бюджет кампании не подтверждён или пуст — запуск отложен"
            await session.commit()
            continue
        cp.state, cp.attempts, cp.updated_at = "resuming", (cp.attempts or 0) + 1, now()
        await session.commit()  # намерение записано до вызова WB
        try:
            await client.start(int(cp.advert_id))
        except (WBError, WBNetworkError) as e:
            cp.error = str(e)[:500]
            await session.commit()
            continue  # остаётся «resuming»: следующий цикл сверит статус, а не запустит вслепую
        cp.resumed, cp.state, cp.error = True, "resumed", None
        await session.commit()
        msg += f"Кампания {cp.advert_id} снова запущена (новые сутки после потолка расхода). "
    return msg


async def enforce_cap(session, seller: Seller) -> str:
    """Потолок расхода кабинета: при превышении — пауза кампаний с товарами под ИИ; в новые сутки — запуск
    тех, что ПОДТВЕРЖДЁННО поставил на паузу сервис. Попытка паузы и её подтверждение — разные состояния
    (CapPause.state). Работает только при отданном управлении и без DRY_RUN/стоп-крана."""
    if settings.dry_run or seller.halted or not seller.autopilot:
        return ""
    client = WBClient(decrypt(seller.token_enc), seller.id)
    today = msk_now().date().isoformat()
    from . import notify
    msg = await _resume_capped(session, seller, client, today)
    if not seller.daily_cap:
        return msg
    # для паузы хватает известной части расхода: она уже не меньше потолка
    spent = dayspend.day_spend((await session.scalars(select(Item).where(Item.seller_id == seller.id))).all(), today).cabinet
    if spent < seller.daily_cap:
        return msg
    ai = {p.nm_id for p in (await session.scalars(select(Product).where(
        Product.seller_id == seller.id, Product.ai_enabled.is_(True)))).all()}
    targets = sorted({it.advert_id for it in (await session.scalars(select(Item).where(
        Item.seller_id == seller.id, Item.status == 9))).all() if it.nm_id in ai})
    paused = []
    for aid in targets:
        row = (await session.scalars(select(CapPause).where(
            CapPause.seller_id == seller.id, CapPause.advert_id == aid, CapPause.day == today))).first()
        if row is not None:
            await session.refresh(row)
            if row.state in ("confirmed", "ambiguous", "released", "resuming", "resumed"):
                continue  # сегодня уже сделано (или неясно, кем) — не дублируем
            fresh = row.updated_at is not None and now() - _aware(row.updated_at) < CAP_ATTEMPT_TTL
            if row.state == "attempt" and fresh:
                continue  # попытку ведёт параллельный цикл
            # «attempt» без ответа (сбой/перезапуск) и «failed»: сначала сверяем состояние в WB
            status = await _advert_state(client, aid)
            if status is None:
                continue
            if status == 11:  # пауза есть, но кто её поставил — неизвестно: сами не возобновим
                row.state, row.updated_at = "ambiguous", now()
                row.error = "пауза видна в WB, но исход попытки не подтверждён"
                await session.commit()
                continue
            if status != 9 or (row.attempts or 0) >= CAP_MAX_ATTEMPTS:
                continue
        else:
            status = await _advert_state(client, aid)
            if status != 9:  # уже на паузе/не активна (в т. ч. поставили вручную) — не наша, не трогаем
                continue
            row = CapPause(seller_id=seller.id, advert_id=aid, day=today, attempts=0)
            session.add(row)
        row.state, row.attempts, row.updated_at = "attempt", (row.attempts or 0) + 1, now()
        try:
            await session.commit()  # попытка записана ДО вызова WB
        except IntegrityError:  # параллельный цикл успел раньше (уникальность кампания+сутки) — не дублируем
            await session.rollback()
            continue
        try:
            await client.pause(int(aid))
        except (WBError, WBNetworkError) as e:
            row.error = str(e)[:500]
            status = await _advert_state(client, aid)
            # ответ потерян, но пауза могла пройти — «ambiguous», а не «failed»
            row.state = "ambiguous" if status == 11 else "failed"
            row.updated_at = now()
            await session.commit()
            continue
        status = await _advert_state(client, aid)  # подтверждение — повторное чтение статуса
        if status == 11:
            row.state, row.error = "confirmed", None
            paused.append(aid)
        else:
            row.state = "failed"
            row.error = "пауза не подтверждена: статус не 11" if status is not None else "статус не прочитан"
        row.updated_at = now()
        await session.commit()
    if paused:
        msg += (f"Потолок расхода кабинета: потрачено {spent:.0f} из {seller.daily_cap:g} ₽ — на паузу до завтра: "
                + ", ".join(map(str, paused)))
        await notify.send("⛔ " + msg, seller=seller)
    return msg


async def pace_all():
    """Быстрый цикл ставок по всем кабинетам. Ошибка одного кабинета не роняет остальные."""
    async with Session() as session:
        seller_ids = (await session.scalars(select(Seller.id).where(Seller.platform == "wb", served()))).all()
    for sid in seller_ids:
        async with LOCK, Session() as session:
            seller = await session.get(Seller, sid)

            async def failed(what: str, e: Exception):
                # запрет WB — обычное дело, без трассировки; после rollback объект кабинета просрочен —
                # перечитываем, иначе следующий шаг (потолок расхода, пополнение) падает на ленивой загрузке
                if isinstance(e, WBError):
                    log.warning("%s, seller %s: %s", what, sid, e)
                else:
                    log.exception("%s, seller %s", what, sid)
                await session.rollback()
                await session.refresh(seller)

            try:
                await pace_seller(session, seller)
            except Exception as e:
                await failed("bid cycle", e)
            try:
                await enforce_cap(session, seller)
            except Exception as e:
                await failed("daily cap", e)
            try:
                from .budget_runner import topup_seller  # здесь, чтобы не было циклического импорта
                await topup_seller(session, seller)
            except Exception as e:
                await failed("budget top-up", e)
