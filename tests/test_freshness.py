"""P0 #214, остаток свежести и полноты: частичный ответ fullstats, сбой источника, потолок кабинета,
экраны и отчёты. Синтетика, WB — заглушка."""
import asyncio
from datetime import datetime, timezone

import pytest
from sqlalchemy import select

from app import budget_runner, factors, runner
from app.models import BudgetRule, Decision, Item
from test_dayspend import TODAY, StatsWB, _stat, env, it, run, seed, wb  # noqa: F401
from test_home import scenario


def cycle(maker, items, stats, products=(), fail=None, cap=None):
    """Быстрый цикл ставок (как в pace_all: при сбое — откат сессии), затем что он оставил."""
    StatsWB.stats, StatsWB.fail = stats, fail

    async def f():
        async with maker() as s:
            seller = await seed(s, list(products), items)
            seller.token_enc, seller.daily_cap = "x", cap
            await s.commit()
            sid = seller.id
            try:
                await runner.pace_seller(s, seller)
            except Exception:
                await s.rollback()
        async with maker() as s:
            blocked = await budget_runner.over_limit_adverts(s, sid)
            return (await runner.cabinet_spend(s, sid), blocked, (await s.scalars(select(Decision))).all())
    return run(f())


def raises(ds):
    return [d for d in ds if d.new_bid > d.old_bid]


def two():  # расход отстаёт от плана: без пометки ставку подняли бы
    return [it(advert=1, spend=120, bid=120), it(advert=2, status=11, spend=1400, bid=120)]


def test_partial_answer_is_not_confirmed_for_raise_topup_and_start(env, wb):
    spent, blocked, ds = cycle(env, two(), [_stat(1, 10, 120)], [dict(nm_id=10, daily_budget=10000)])
    assert not raises(ds)
    assert blocked == {1, 2}          # пополнение кампаний товара
    assert spent is None              # значит, нет и пополнения под потолком, и возобновления


def test_full_answer_is_confirmed_again(env, wb):
    spent, blocked, ds = cycle(env, two(), [_stat(1, 10, 120), _stat(2, 10, 1400)], [dict(nm_id=10, daily_budget=10000)])
    assert spent == 1520 and blocked == set() and raises(ds)


def test_partial_answer_without_any_limit_blocks_topup_of_that_campaign(env, wb):
    _, blocked, _ = cycle(env, two(), [_stat(1, 10, 120)])
    assert blocked == set()

    async def f():
        async with env() as s:
            return await budget_runner.unconfirmed_adverts(s, 1)
    assert run(f()) == {2}


def test_source_failure_distrusts_old_snapshot(env, wb):
    spent, blocked, _ = cycle(env, [it(spend=200, bid=120)], [], [dict(nm_id=10, daily_budget=10000)],
                              fail=runner.WBError("500"))
    assert spent is None and blocked == {1}


def test_stale_spend_is_not_confirmed(env):
    async def f():
        async with env() as s:
            seller = await seed(s, [], [it(spend=200, age=130)])
            return await runner.cabinet_spend(s, seller.id)
    assert run(f()) is None


def test_cabinet_cap_with_unknown_spend_blocks_raise(env, wb):
    _, _, ds = cycle(env, [it(advert=1, spend=10, bid=120), it(advert=2, status=11, spend=None, bid=120)],
                     [_stat(1, 10, 10)], [dict(nm_id=10)], cap=5000)
    assert not raises(ds)


def test_factors_do_not_read_unloaded_days_as_no_ads_or_no_orders():
    days = [f"2026-12-{d:02d}" for d in range(1, 11)]
    sales = [{"nm_id": 1, "day": d, "orders_qty": 2, "orders_sum": 200} for d in days[:8]]
    ads = [{"nm_id": 1, "day": d, "spend": 10, "orders": 1} for d in days[:4]]
    rows = factors.series(days, sales, [], ads, [], ads_known=set(days[:6]), sales_known=set(days[:8]))[1]
    assert [r["day"] for r in rows] == days[:8]
    assert [r["ads_known"] for r in rows] == [True] * 6 + [False] * 2


@pytest.mark.parametrize("days", [7, 14, 30, 90])
def test_finance_and_chat_mark_missing_ad_days(tmp_path, days):
    scenario(tmp_path, f"DAYS = {days}\n" + r'''
full = get(f"/api/sellers/1/finance?days={DAYS}")
assert full["ads_gaps"] == "", full["ads_gaps"]
async def hole(s):
    await s.execute(delete(DataDay).where(DataDay.seller_id == 1, DataDay.source == "ads", DataDay.day == day(1)))
    s.add(DataDay(seller_id=1, source="ads", day=day(1), complete=False, note="WB не прислал статистику кампании 7"))
do(hole)
r = get(f"/api/sellers/1/finance?days={DAYS}")
assert "кампании 7" in r["ads_gaps"], r["ads_gaps"]
assert r["totals"]["ads"] == full["totals"]["ads"]   # известный расход не стёрт
''')


def test_screens_do_not_show_unknown_spend_as_zero(tmp_path):
    scenario(tmp_path, r'''
today = runner.msk_now().date().isoformat()
async def unknown(s):
    for i in (await s.scalars(select(Item).where(Item.seller_id == 1))).all():
        i.spend_today, i.spend_day = None, None
do(unknown)
o = get("/api/sellers/1/overview")
assert o["totals"]["spend_today"] is None and o["totals"]["spend_today_partial"], o["totals"]
assert all(p["totals"]["spend_today"] is None for p in o["products"])
shop = [x for x in get("/api/sellers") if x["id"] == 1][0]
assert shop["spend_today"] is None, shop
assert all(x["spend_today"] is None for x in get("/api/sellers/1/budgets")["campaigns"])
d = get("/api/sellers/1/sales")
assert d["ads_complete"] is False
''')


class CapWB:
    paused, started, status = [], [], 9

    def __init__(self, *a, **kw):
        pass

    async def campaigns_count(self):
        return {"adverts": [{"status": CapWB.status, "advert_list": [{"advertId": 1}]}]}

    async def pause(self, advert_id):
        CapWB.paused.append(advert_id)
        CapWB.status = 11

    async def start(self, advert_id):
        CapWB.started.append(advert_id)

    async def budgets(self, ids):
        return {i: 1000.0 for i in ids}

    async def set_bid(self, *a):
        raise AssertionError("ставка не должна уходить в WB")


@pytest.fixture
def capwb(env, monkeypatch):
    from app.config import settings
    CapWB.paused, CapWB.started, CapWB.status = [], [], 9
    monkeypatch.setattr(runner, "WBClient", CapWB)
    monkeypatch.setattr(runner, "decrypt", lambda x: "t")
    object.__setattr__(settings, "dry_run", False)
    yield env
    object.__setattr__(settings, "dry_run", True)


def test_known_part_over_cap_still_pauses(capwb):
    async def f():
        async with capwb() as s:
            seller = await seed(s, [dict(nm_id=10)], [it(advert=1, spend=1600), it(advert=2, status=11, spend=None)])
            seller.autopilot, seller.daily_cap = True, 1500
            await s.commit()
            await runner.enforce_cap(s, seller)
    run(f())
    assert CapWB.paused == [1]


def test_manual_raise_is_refused_on_partial_data(capwb):
    async def f():
        async with capwb() as s:
            seller = await seed(s, [dict(nm_id=10)], [it(advert=1, spend=100, bid=120, stats_partial=True)])
            d = Decision(seller_id=seller.id, advert_id=1, nm_id=10, placement="combined", payment_type="cpm",
                         old_bid=120, new_bid=140, reason="x")
            s.add(d)
            await s.commit()
            await runner.apply_decision(s, seller, d)
            return d.status, d.error
    status, error = run(f())
    assert status == "rejected" and "не повышаем" in error


def test_campaign_with_partial_data_is_not_restarted(capwb):
    from app.models import CapPause
    CapWB.status = 11

    async def f():
        async with capwb() as s:
            seller = await seed(s, [dict(nm_id=10)], [it(advert=1, status=11, spend=0, stats_partial=True)])
            seller.autopilot = True
            s.add(CapPause(seller_id=seller.id, advert_id=1, day="2026-12-27", state="confirmed", attempts=1))
            await s.commit()
            await runner.enforce_cap(s, seller)
    run(f())
    assert CapWB.started == []
