"""#317: одно правило свежести дневного расхода — 5/60/95 минут, сутки МСК, ноль, частичный ответ, пауза,
изоляция магазинов; ставки, пополнения, запуск, API и экраны. Синтетика, WB — заглушка."""
import os
from datetime import timedelta

import pytest
from sqlalchemy import select

from app import budget_runner, dayspend, runner
from app.models import CapPause, Decision, Item
from test_browser import Tab, _serve, browser  # noqa: F401
from test_dayspend import NOW, TODAY, env, it, run, seed  # noqa: F401
from test_freshness import CapWB, capwb  # noqa: F401
from test_home import scenario


@pytest.mark.parametrize("age,doubt", [(5, False), (60, False), (61, True), (95, True)])
def test_age_decides_confirmation(age, doubt):
    ds = dayspend.day_spend([it(spend=1400, age=age)], TODAY, NOW)
    assert ds.cabinet == 1400 and ds.doubt is doubt  # сумма остаётся нижней оценкой
    assert bool(ds.blocks_raise(10, None)) is doubt  # без лимита товара и кабинета правило то же


def test_zero_day_change_pause_and_missing_time():
    check = lambda **kw: dayspend.unconfirmed(it(**kw), TODAY, NOW)  # noqa: E731
    assert not check(spend=0)                                  # свежий ноль — настоящий ноль
    assert check(spend=0, age=95)
    assert check(spend=1400, day="2026-12-27")                 # вчерашнее — не сегодняшнее
    assert check(spend=1400, status=11, age=95)                # пауза тоже тратила сегодня
    assert check(spend=1400, spend_at=None)
    assert not check(spend=1400, status=7, age=95)             # завершённая больше не тратит


@pytest.mark.parametrize("age,blocked", [(5, False), (95, True)])
def test_stale_spend_blocks_topup_and_manual_raise_without_limits(capwb, age, blocked):
    async def f():
        async with capwb() as s:
            seller = await seed(s, [dict(nm_id=10)], [it(advert=1, spend=1400, bid=120, age=age)])
            d = Decision(seller_id=seller.id, advert_id=1, nm_id=10, placement="combined", payment_type="cpm",
                         old_bid=120, new_bid=140, reason="x")
            s.add(d)
            await s.commit()
            topup = await budget_runner.unconfirmed_adverts(s, seller.id)
            if blocked:  # свежий расход пропускаем: заглушка запрещает отправку ставки
                await runner.apply_decision(s, seller, d)
            return topup, d.status
    topup, status = run(f())
    assert topup == ({1} if blocked else set())
    assert status == ("rejected" if blocked else "proposed")


@pytest.mark.parametrize("age,started", [(5, [1]), (95, [])])
def test_stale_spend_blocks_restart_without_cap(capwb, age, started):
    CapWB.status = 11

    async def f():
        async with capwb() as s:
            day = runner.msk_now().date().isoformat()
            seller = await seed(s, [dict(nm_id=10)], [it(advert=1, status=11, spend=0, day=day, age=age)])
            seller.autopilot = True
            s.add(CapPause(seller_id=seller.id, advert_id=1, day="2000-01-01", state="confirmed", attempts=1))
            await s.commit()
            await runner.enforce_cap(s, seller)
    run(f())
    assert CapWB.started == started


def test_api_marks_stale_spend_without_mixing_shops_or_zones(tmp_path):
    scenario(tmp_path, r'''
today = runner.msk_now().date().isoformat()
def age(minutes, spend=100, day=today):
    async def f(s):
        for i in (await s.scalars(select(Item).where(Item.seller_id == 1))).all():
            i.status, i.stats_partial, i.spend_today, i.spend_day, i.spend_at = 9, False, spend, day, now() - timedelta(minutes=minutes)
    do(f)
def view():
    o = get("/api/sellers/1/overview")
    shop = [x for x in get("/api/sellers") if x["id"] == 1][0]
    return o, shop, get("/api/sellers/1/budgets")["campaigns"], get("/api/sellers/1/items"), get("/api/sellers/1/sales")

async def two_zones(s):
    i = (await s.scalars(select(Item).where(Item.seller_id == 1))).first()
    s.add(Item(seller_id=1, advert_id=i.advert_id, nm_id=i.nm_id, placement="recommendations", status=9,
               payment_type=i.payment_type, bid=i.bid, views=0, clicks=0, orders=0, spend=0, revenue=0))
do(two_zones)
age(5)
o, shop, camps, items, sales = view()
exact = o["totals"]["spend_today"]
assert exact and not o["totals"]["spend_today_partial"] and not shop["spend_today_partial"], o["totals"]
assert not any(c["partial"] for c in camps) and not any(i["spend_today_partial"] for i in items)
assert round(sum(c["spend_today"] for c in camps), 2) == exact, camps   # зоны не удваивают расход
others = [x for x in get("/api/sellers") if x["id"] != 1]
assert sales["ads_complete"] is True, sales

age(95)
o, shop, camps, items, sales = view()
assert o["totals"]["spend_today"] == exact and o["totals"]["spend_today_partial"], o["totals"]  # нижняя оценка
assert all(p["totals"]["spend_today_partial"] for p in o["products"])
assert shop["spend_today"] == exact and shop["spend_today_partial"]
assert all(c["partial"] for c in camps) and all(i["spend_today_partial"] for i in items)
assert sales["ads_complete"] is False
assert [x for x in get("/api/sellers") if x["id"] != 1] == others   # чужой и соседний магазин не задеты

age(5, spend=0)
o, shop, camps, items, sales = view()
assert o["totals"]["spend_today"] == 0 and not o["totals"]["spend_today_partial"], o["totals"]

age(5, day=day(0))
o, shop, camps, items, sales = view()
assert o["totals"]["spend_today"] is None and o["totals"]["spend_today_partial"], o["totals"]
assert all(i["spend_today"] is None and i["spend_today_partial"] for i in items)
assert sales["ads_complete"] is False
''')


def test_screen_shows_stale_spend_as_unconfirmed(tmp_path, browser):
    """Эмулятор телефона: устаревший расход виден как «≥ … не подтверждён», страница не шире экрана."""
    import sqlite3

    p, url = _serve(tmp_path)
    try:
        with sqlite3.connect(tmp_path / "t.db") as con:
            con.execute("update items set spend_at = datetime(spend_at, '-95 minutes') where seller_id = 1")
        t = Tab(browser, url, size=(390, 844))
        t.go("#/shop/1/ads")
        t.p.wait_for_selector("text=не подтверждён")
        assert "≥" in t.p.inner_text("body") and not t.errors, t.errors
        assert t.p.evaluate("document.documentElement.scrollWidth - window.innerWidth") <= 0
        t.p.screenshot(path=str(tmp_path / "stale.png"))
        if os.environ.get("SHOT"):
            t.p.screenshot(path=os.environ["SHOT"])
        t.ctx.close()
    finally:
        p.kill()
