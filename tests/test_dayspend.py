"""P0 #214, п. 3: дневной расход за сутки МСК по всем статусам и жёсткий лимит. Синтетика, WB — заглушка."""
import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app import budget_runner, dayspend, runner
from app import engine as eng
from app.config import settings
from app.models import Base, Decision, Item, Product, Seller

TODAY = "2026-12-28"
NOW = datetime.now(timezone.utc)  # возраст статистики считается от реального времени, сутки МСК подменены


def run(coro):
    return asyncio.run(coro)


def it(advert=1, nm=10, placement="combined", status=9, spend=0.0, day=TODAY, age=5, bid=400.0, **kw):
    d = dict(seller_id=1, advert_id=advert, nm_id=nm, placement=placement, status=status, payment_type="cpm",
             bid=bid, min_bid=100.0, views=5000, clicks=100, orders=10, spend=300.0, revenue=40000.0,
             spend_today=spend, spend_day=day if spend is not None else None,
             spend_at=NOW - timedelta(minutes=age) if spend is not None else None)
    d.update(kw)
    return Item(**d)


# ---------- чистая логика ----------
def old_active_only(items):  # как было до правки: только активные кампании
    return sum(i.spend_today or 0 for i in items if i.status == 9)


def test_regression_paused_1480_plus_active_50_is_1530():
    items = [it(advert=1, status=11, spend=1480), it(advert=2, status=9, spend=50)]
    assert old_active_only(items) == 50                       # до: 50 → «можно повышать» при лимите 1500
    ds = dayspend.day_spend(items, TODAY, NOW)
    assert ds.by_nm[10] == 1530 and ds.cabinet == 1530         # после: 1530
    assert eng.over_limit(ds.by_nm[10], 1500)


def test_zones_not_double_counted():
    items = [it(advert=2, placement="search", spend=50), it(advert=2, placement="recommendations", spend=50),
             it(advert=1, status=11, spend=1480)]
    assert dayspend.day_spend(items, TODAY, NOW).by_nm[10] == 1530


def test_stale_day_none_and_finished_campaigns():
    ds = dayspend.day_spend([it(spend=300, day="2026-12-27")], TODAY, NOW)  # вчерашнее — неизвестно, не ноль
    assert 10 in ds.unknown_nm and ds.cabinet_unknown and ds.cabinet == 0
    assert dayspend.day_spend([it(spend=None)], TODAY, NOW).cabinet_unknown
    ds = dayspend.day_spend([it(advert=3, status=7, spend=None, spend_day=None), it(spend=10)], TODAY, NOW)
    assert not ds.cabinet_unknown and ds.cabinet == 10         # завершённая кампания не мешает


def test_day_boundary_msk():
    # 23:59 и 00:01 МСК: значение «за сегодня» годится только в те же сутки
    assert not dayspend.day_spend([it(spend=100, day="2026-12-28")], "2026-12-28", NOW).cabinet_unknown
    assert dayspend.day_spend([it(spend=100, day="2026-12-28")], "2026-12-29", NOW).cabinet_unknown


def test_lag_is_reported():
    ds = dayspend.day_spend([it(spend=10, age=5), it(advert=2, spend=10, age=130)], TODAY, NOW)
    assert round(ds.lag_min) == 130 and ds.lagging and "130" in ds.lag_note()
    assert not dayspend.day_spend([it(spend=10, age=5)], TODAY, NOW).lagging


def test_hard_limit_is_not_target_pace():
    assert eng.over_limit(1500, 1500) and eng.over_limit(1530, 1500)
    assert not eng.over_limit(1499, 1500) and not eng.over_limit(5000, None) and not eng.over_limit(5000, 0)
    # целевой темп: отставание от плана при расходе ниже лимита — повышение, лимит ещё не достигнут
    r = eng.pace("cpm", 200, 100, eng.Rule(), 1500, 100, 0.5)
    assert r.new_bid and r.new_bid > 200


# ---------- решения на заглушках ----------
@pytest.fixture
def env(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/t.db")
    maker = async_sessionmaker(engine, expire_on_commit=False)

    async def init():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
    run(init())
    monkeypatch.setattr(runner, "msk_now", lambda: datetime(2026, 12, 28, 16, 0, tzinfo=runner.MSK))
    object.__setattr__(settings, "dry_run", True)
    yield maker
    run(engine.dispose())


async def seed(s, products, items):
    seller = Seller(name="x", token_enc="x", autopilot=False)
    s.add(seller)
    await s.flush()
    for p in products:
        s.add(Product(seller_id=seller.id, ai_enabled=True, margin=300, buyout_pct=100, stock_days=30, **p))
    for i in items:
        i.seller_id = seller.id
        s.add(i)
    await s.commit()
    return seller


def decide(maker, products, items):
    async def f():
        async with maker() as s:
            seller = await seed(s, products, items)
            await runner.decide_seller(s, seller)
            return (await s.scalars(select(Decision))).all()
    return run(f())


def test_paused_spend_stops_raise_at_hard_limit(env):
    ds = decide(env, [dict(nm_id=10, daily_budget=1500)],
                [it(advert=1, status=11, spend=1480, bid=300), it(advert=2, status=9, spend=50, bid=200)])
    assert ds, "лимит достигнут — ставка активной кампании идёт на минимум"
    assert all(d.new_bid < d.old_bid for d in ds) and all(d.advert_id == 2 for d in ds)
    assert ds[0].new_bid == 100 and "исчерпан" in ds[0].reason


def test_below_limit_pace_may_raise(env):  # контроль: без паузы расход 50 из 1500 к 16:00 — темп отстаёт
    ds = decide(env, [dict(nm_id=10, daily_budget=1500)], [it(advert=2, status=9, spend=50, bid=120)])
    assert ds and ds[0].new_bid > ds[0].old_bid, ds[0].reason


def test_shared_campaign_does_not_stop_other_products(env):
    ds = decide(env, [dict(nm_id=10, daily_budget=1500), dict(nm_id=11, daily_budget=1500)],
                [it(advert=1, nm=10, spend=1600, bid=300), it(advert=1, nm=11, spend=750, bid=120),
                 it(advert=1, nm=10, spend=1600, placement="search", bid=300)])
    assert ds and {d.nm_id for d in ds} == {10}
    assert all(d.new_bid < d.old_bid for d in ds)


def test_stale_stats_do_not_raise_and_say_so(env):
    fresh = decide(env, [dict(nm_id=10, daily_budget=1500)], [it(spend=50, bid=120, age=5)])
    assert fresh and fresh[0].new_bid > fresh[0].old_bid, fresh[0].reason


def test_lagging_stats_block_raise(env):
    ds = decide(env, [dict(nm_id=10, daily_budget=1500)], [it(spend=50, bid=120, age=180)])
    assert not [d for d in ds if d.new_bid > d.old_bid]


def test_yesterday_spend_is_unknown_no_changes(env):
    assert decide(env, [dict(nm_id=10, daily_budget=1500)], [it(spend=1600, day="2026-12-27", bid=300)]) == []


def test_topup_blocked_by_hard_limit(env):
    async def f():
        async with env() as s:
            seller = await seed(s, [dict(nm_id=10, daily_budget=1500)],
                                [it(advert=1, status=11, spend=1480), it(advert=2, spend=50)])
            return await budget_runner.over_limit_adverts(s, seller.id), await runner.cabinet_spend(s, seller.id)
    blocked, cab = run(f())
    assert blocked == {1, 2} and cab == 1530


# ---------- P0 #214, п. 4: частичный ответ WB, сбой цикла, старый снимок ----------
class StatsWB:
    advert_rows, stats, fail = [], [], None

    def __init__(self, *a, **kw):
        pass

    async def adverts(self, ids):
        raise runner.WBWait("окно не открыто")

    async def fullstats(self, ids, begin, end):
        if StatsWB.fail:
            raise StatsWB.fail
        return StatsWB.stats


def _stat(advert, nm, spend):  # ответ fullstats WB по одной кампании за сегодня
    return {"advertId": advert, "days": [{"date": TODAY, "apps": [{"nms": [{"nmId": nm, "sum": spend}]}]}]}


def pace(maker, products, items, stats, fail=None):
    StatsWB.stats, StatsWB.fail = stats, fail

    async def f():
        async with maker() as s:
            seller = await seed(s, products, items)
            seller.token_enc = "x"
            await s.commit()
            err = None
            try:
                await runner.pace_seller(s, seller)
            except Exception as e:  # как в runner.pace_all: сбой цикла откатывает сессию
                err = e
                await s.rollback()
            rows = {(i.advert_id, i.nm_id): (i.spend_today, i.spend_day) for i in (await s.scalars(select(Item))).all()}
            return err, rows, (await s.scalars(select(Decision))).all()
    return run(f())


@pytest.fixture
def wb(monkeypatch):
    monkeypatch.setattr(runner, "WBClient", StatsWB)
    monkeypatch.setattr(runner, "decrypt", lambda x: "t")


def test_partial_response_keeps_known_1400(env, wb):
    # из двух кампаний WB прислал одну; у второй ранее известно 1400 (лимит 1500): не обнуляем, лимит достигнут
    err, rows, ds = pace(env, [dict(nm_id=10, daily_budget=1500)],
                         [it(advert=1, status=9, spend=120, bid=300), it(advert=2, status=11, spend=1400, bid=300)],
                         [_stat(1, 10, 120)])
    assert err is None
    assert rows[(2, 10)] == (1400, TODAY) and rows[(1, 10)] == (120, TODAY)
    assert ds and all(d.new_bid < d.old_bid for d in ds), "1520 ≥ 1500: ставка на минимум, не повышение"


def test_missing_campaign_without_history_is_unknown_not_zero(env, wb):
    err, rows, ds = pace(env, [dict(nm_id=10, daily_budget=1500)],
                         [it(advert=1, status=9, spend=0, bid=120), it(advert=2, status=11, spend=None, bid=120)],
                         [_stat(1, 10, 0)])
    assert rows[(1, 10)] == (0, TODAY)            # явный ноль в ответе — это ноль
    assert rows[(2, 10)] == (None, None)          # пропуск — неизвестно, не ноль
    assert not [d for d in ds if d.new_bid > d.old_bid], "при неизвестном расходе ставку не повышаем"


def test_empty_response_keeps_known_and_marks_unknown_otherwise(env, wb):
    err, rows, _ = pace(env, [], [it(advert=1, spend=700), it(advert=2, spend=300, day="2026-12-27")], [])
    assert rows[(1, 10)][0] == 700 and rows[(2, 10)] == (None, None)  # вчерашнее не переносим


def test_known_spend_never_decreases_within_day(env, wb):
    err, rows, _ = pace(env, [], [it(advert=1, spend=700)], [_stat(1, 10, 650)])
    assert rows[(1, 10)][0] == 700


def test_cycle_failure_keeps_old_snapshot_and_does_not_raise(env, wb):
    err, rows, ds = pace(env, [dict(nm_id=10, daily_budget=1500)], [it(advert=1, spend=1400, bid=120, age=200)],
                         [], fail=runner.WBError("429"))
    assert err is not None and rows[(1, 10)] == (1400, TODAY) and ds == []


def test_stale_snapshot_blocks_raise(env):
    ds = decide(env, [dict(nm_id=10, daily_budget=1500)], [it(spend=50, bid=120, age=130)])
    assert not [d for d in ds if d.new_bid > d.old_bid]


def test_carry_spend_rules():
    c = dayspend.carry_spend
    now = datetime.now(timezone.utc)
    assert c(None, None, None, {"spend_today": 0.0}, TODAY, now) == (0.0, TODAY, now)
    assert c(1400, TODAY, "old", None, TODAY, now) == (1400.0, TODAY, "old")
    assert c(1400, TODAY, "old", {"spend_today": 1450.0}, TODAY, now) == (1450.0, TODAY, now)
    assert c(1400, "2026-12-27", "old", None, TODAY, now) == (None, None, None)
    assert c(1400, "2026-12-27", "old", {"spend_today": 5.0}, TODAY, now) == (5.0, TODAY, now)
    assert c(None, None, None, None, TODAY, now) == (None, None, None)
