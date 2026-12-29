"""agents-hq#337: полнота рекламной аналитики. Пропуск кампании или товара не делает день полным, известный расход
не пропадает, магазин вне общего итога делает общую долю неизвестной. Только синтетика."""
from datetime import date

import pytest
from sqlalchemy import select

from app import budget_runner, coverage, dashboard, dashboard_all, dayspend, home, runner
from app.ad_history import store
from app.models import AdDay, AdGap, DataDay, Item
from tests.harness import scenario
from tests.test_ad_history import raw, run, setup
from tests.test_history import D, AdsWB, _seller, maker  # noqa: F401

D1, D2, TODAY = "2026-12-27", "2026-12-28", "2026-12-29"


def two_days(advert, nm, spend):
    a, b = raw(advert, D1, nm, spend), raw(advert, D2, nm, spend)
    a["days"] += b["days"]
    return a


async def load(m, payload, asked=(1, 2), active=(1, 2), backfill=False, seller=1):
    async with m() as s:
        gaps = await store(s, seller, payload, asked, active, D1, D2, TODAY, backfill=backfill)
        await s.commit()
    return gaps


async def state(m):
    async with m() as s:
        known, gaps = await coverage.known_days(s, 1, "ads", D1, D2)
        spend = {r.day: 0.0 for r in (await s.scalars(select(AdDay))).all()}
        for r in (await s.scalars(select(AdDay))).all():
            spend[r.day] += r.spend
        owed = {(r.day, r.advert_id) for r in (await s.scalars(select(AdGap))).all()}
    return known, spend, owed


def test_partial_full_and_partial_again_keeps_500_without_double_count(tmp_path):
    m = setup(tmp_path)

    async def go():
        await load(m, [two_days(1, 10, 500)])  # кампания 2 активна, ответа по ней нет
        assert await state(m) == (set(), {D1: 500, D2: 500}, {(D1, 2), (D2, 2)})
        full = [two_days(1, 10, 500), two_days(2, 11, 100)]
        for _ in range(2):  # полный ответ и его повтор
            await load(m, full)
            assert await state(m) == ({D1, D2}, {D1: 600, D2: 600}, set())
        await load(m, [two_days(2, 11, 100)])  # снова неполный: пропала кампания с 500
        known, spend, _ = await state(m)
        assert spend == {D1: 600, D2: 600} and D2 not in known
    run(go())


def test_gap_survives_status_change_and_disappearance(tmp_path):
    m = setup(tmp_path)

    async def go():
        await load(m, [two_days(1, 10, 500)])
        for asked in ((1, 2), (1,)):  # кампания 2 уже не активна, потом и вовсе не запрашивается
            await load(m, [two_days(1, 10, 500)], asked=asked, active=(1,))
            assert (await state(m))[0] == set()
        await load(m, [], asked=(), active=())  # «рекламы нет вовсе» старый пропуск не закрывает
        assert (await state(m))[0] == set()
        await load(m, [two_days(1, 10, 500), {"advertId": 2, "days": []}])  # кампания в ответе, но дней нет
        assert (await state(m))[0] == set()
        await load(m, [two_days(1, 10, 500), {"advertId": 2, "days": [{"date": D1}, {"date": D2, "apps": []}]}])  # явный ноль
        assert await state(m) == ({D1, D2}, {D1: 500, D2: 500}, set())
    run(go())


def test_answered_campaign_without_known_day_or_product_is_incomplete(tmp_path):
    m = setup(tmp_path)

    async def go():
        full = raw(1, D1, 10, 500)
        full["days"] += raw(1, D2, 10, 300)["days"] + raw(1, D2, 11, 40)["days"]
        await load(m, [full], asked=(1,), active=(1,))
        assert (await state(m))[0] == {D1, D2}
        short = raw(1, D1, 10, 500)
        short["days"] += raw(1, D2, 10, 300)["days"]  # нет товара 11 за D2
        await load(m, [short], asked=(1,), active=(1,))
        await load(m, [short], asked=(1,), active=(1,))
        assert await state(m) == ({D1}, {D1: 500, D2: 340}, {(D2, 1)})
        await load(m, [full], asked=(1,), active=(1,))
        assert await state(m) == ({D1, D2}, {D1: 500, D2: 340}, set())
    run(go())


def test_backfill_window_stays_incomplete_until_answered(tmp_path):
    m = setup(tmp_path)

    async def go():
        await load(m, [two_days(1, 10, 500)], backfill=True)
        assert (await state(m))[0] == set()
        await load(m, [two_days(1, 10, 500)], asked=(1,), active=(), backfill=True)
        assert (await state(m))[0] == set()
        await load(m, [two_days(1, 10, 500), two_days(2, 11, 100)], backfill=True)
        assert (await state(m))[0] == {D1, D2}
    run(go())


def test_mark_made_before_gap_table_is_not_overwritten(tmp_path):
    m = setup(tmp_path)

    async def go():
        async with m() as s:  # так день помечала прежняя версия: только отметка, без AdGap
            s.add(DataDay(seller_id=1, source="ads", day=D2, complete=False, note="WB не прислал статистику кампании 2"))
            await s.commit()
        await load(m, [two_days(1, 10, 500)], asked=(1,), active=(1,))
        assert (await state(m))[0] == {D1}
    run(go())


def sale(nm, day, total):
    return {"nm_id": nm, "day": day, "orders_qty": 1, "orders_sum": total, "sales_qty": 1, "sales_sum": total, "returns_qty": 0}


def shop(ads_known):
    ads = [{"nm_id": 1, "day": D2, "spend": 500}]
    d = dashboard.build([sale(1, D2, 1000)], ads, {1: 900}, 7, date(2026, 12, 28), sales_known=set(days7()),
                        ads_known=ads_known)
    d["products"] = dashboard.products_table([sale(1, D2, 1000)], ads, [], {1: 900}, {}, {}, (d["from"], d["to"]),
                                             ("2026-12-15", "2026-12-21"), ads_complete=d["totals"]["ads_known"])
    return d


def days7():
    return [f"2026-12-{n}" for n in range(15, 29)]


def test_incomplete_ad_day_shows_known_part_but_not_total(tmp_path):
    d = shop(set(days7()) - {D2})
    last, t, p = d["current"][-1], d["totals"], d["products"][0]
    assert last["ad_spend"] is None and last["ad_spend_known"] == 500 and last["profit"] is None
    assert t["ad_spend_known"] == 500 and t["ads_known"] is False and t["drr"] is None and d["profit_incomplete"]
    assert d["delta"]["ad_spend"] is None and d["delta"]["profit"] is None
    assert p["ad_spend"] == 500 and p["ad_partial"] and p["drr"] is None and p["profit_partial"]
    nothing = dashboard.build([], [], {}, 7, date(2026, 12, 28), sales_known=set(), ads_known=set())
    assert nothing["totals"]["ad_spend_known"] is None and nothing["totals"]["ad_spend"] is None  # неизвестно — не ноль
    zero = dashboard.build([], [], {}, 7, date(2026, 12, 28), sales_known=set(days7()), ads_known=set(days7()))
    assert zero["totals"]["ad_spend_known"] == 0 and zero["totals"]["ad_spend"] == 0  # подтверждённый ноль


def test_missing_shop_makes_common_share_unknown():
    a = shop(set(days7()))
    assert a["totals"]["drr"] == 50
    out = dashboard_all.merge([({"id": 1, "name": "А"}, a), ({"id": 2, "name": "Б"}, None)])
    t = out["totals"]
    assert t["ads_known"] is False and t["known"] is False and t["drr"] is None
    assert t["ad_spend_known"] == 500 and t["orders_sum"] == 1000 and out["profit_incomplete"]
    assert all(r["drr"] is None and r["ads_known"] is False for r in out["current"])
    assert out["delta"]["drr"] is None and out["excluded"][0]["id"] == 2
    partial = shop(set(days7()) - {D2})
    total = home.total([{"id": 1, "name": "А", "platform": "wb", "currency": "RUB", "d": partial, "ads_note": None}])
    assert total["ad_spend"] == 500 and total["ads_complete"] is False and total["drr"] is None


def test_screens_api_marks_partial_ads_and_shares(tmp_path):
    scenario(tmp_path, """
        from app import coverage
        from app.db import Session
        def one(): return get("/api/sellers/1/dashboard?days=7")
        full = one()
        assert full["totals"]["ads_known"] and full["totals"]["drr"] is not None
        day = full["to"]
        async def hole():
            async with Session() as s:
                await coverage.mark_days(s, 1, "ads", [day], "9999-01-01", {day: "WB не прислал статистику кампании 502"})
                await s.commit()
        asyncio.run(hole())
        d = one()
        t = d["totals"]
        assert not t["ads_known"] and t["drr"] is None and t["ad_spend_known"] == full["totals"]["ad_spend"]
        assert t["ad_spend"] < t["ad_spend_known"] and d["profit_incomplete"]
        assert all(p["drr"] is None and p["profit_partial"] for p in d["products"])
        common = get("/api/summary/dashboard?days=7")
        assert "кампании 502" in common["gaps"]["ads"]
        assert common["totals"]["drr"] is None and common["totals"]["ad_spend_known"] >= t["ad_spend_known"]
        brief = get("/api/summary?days=7")
        assert brief["totals"]["drr"] is None and not brief["totals"]["ads_complete"]
        assert brief["totals"]["ad_spend_known"] >= t["ad_spend_known"]
        home = get("/api/home?days=7")
        assert home["total"]["drr"] is None and not home["total"]["ads_complete"]
        assert home["total"]["ad_spend"] >= t["ad_spend_known"]
    """)


@pytest.mark.parametrize("answer", [raw(7, D2, 10, 40), {"advertId": 7, "days": []}])
def test_gap_is_closed_only_by_its_own_day(tmp_path, answer):
    """agents-hq#339: пропуск (27-е, кампания 7) не снимается ответом по этой кампании за другой день."""
    m = setup(tmp_path)

    async def go():
        async with m() as s:
            s.add(AdGap(seller_id=1, advert_id=7, day=D1))
            await s.commit()
        for _ in range(2):  # неполный ответ и его повтор
            await load(m, [answer], asked=(7,), active=(7,))
            known, _, owed = await state(m)
            assert (D1, 7) in owed and D1 not in known
        await load(m, [two_days(7, 10, 40)], asked=(7,), active=(7,))
        assert (await state(m))[::2] == ({D1, D2}, set())
    run(go())


def bare(sid, name, currency="RUB", d=None, platform="wb"):
    return {"id": sid, "name": name, "platform": platform, "currency": currency, "d": d, "ads_note": None}


def spent(spend, currency_orders=None, known=True):
    """Сводка магазина с расходом spend за D2; orders=None — отчёт о заказах не получен."""
    sales = [sale(1, D2, currency_orders)] if currency_orders is not None else []
    return dashboard.build(sales, [{"nm_id": 1, "day": D2, "spend": spend}] if spend else [], {}, 7, date(2026, 12, 28),
                           sales_known=set(days7()) if currency_orders is not None else set(),
                           ads_known=set(days7()) if known else set(days7()) - {D2})


def test_shop_without_orders_keeps_its_known_spend():
    """agents-hq#339: A без заказов с известными 500 ₽ + B с заказами и нулём расхода -> «от 500», не 0."""
    a, b, usd = spent(500, known=False), spent(0, 1000), spent(70, 100)
    assert a["totals"]["orders_sum"] is None and a["totals"]["ad_spend_known"] == 500
    shops = [bare(1, "А", d=a), bare(2, "Б", d=b), bare(3, "В", "KZT", usd)]
    t = home.total(shops)
    assert (t["ad_spend"], t["ads_complete"], t["drr"], len(t["excluded"])) == (500, False, None, 2)
    assert home.total(shops[:1])["ad_spend"] == 500 and home.total(shops[2:])["ad_spend"] is None
    out = dashboard_all.merge([(s, s["d"]) for s in shops])
    assert out["totals"]["ad_spend_known"] == 500 and out["totals"]["drr"] is None and not out["totals"]["ads_known"]
    assert out["current"][-1]["ad_spend_known"] == 500 and out["current"][-1]["drr"] is None
    nothing = home.total([bare(1, "А", d=spent(0, known=False))])
    assert nothing["ad_spend"] == 0 and nothing["ads_complete"] is False  # подтверждены только дни без расхода: «от 0»
    assert home.total([bare(1, "А")])["ad_spend"] is None  # ничего не известно — не ноль


def test_api_keeps_spend_of_shop_without_orders(tmp_path):
    scenario(tmp_path, """
        from sqlalchemy import delete
        from app.db import Session
        from app.models import DataDay, SaleDay
        before = get("/api/summary?days=7")
        rub = [s for s in before["shops"] if (s["currency"] or "RUB") == "RUB"]
        known = round(sum(s["totals"]["ad_spend_known"] or 0 for s in rub), 2)
        lost = next(s for s in rub if s["totals"]["ad_spend_known"])
        async def no_orders():
            async with Session() as s:
                await s.execute(delete(SaleDay).where(SaleDay.seller_id == lost["id"]))
                await s.execute(delete(DataDay).where(DataDay.seller_id == lost["id"], DataDay.source == "sales"))
                for d in [r["day"] for r in before["daily"]]:
                    s.add(DataDay(seller_id=lost["id"], source="sales", day=d, complete=False, note="не получен"))
                await s.commit()
        asyncio.run(no_orders())
        brief = get("/api/summary?days=7")
        t = brief["totals"]
        assert t["ad_spend_known"] == known and t["ad_spend"] == known and t["drr"] is None and not t["ads_complete"]
        assert all(not r["ads_complete"] for r in brief["daily"])
        common = get("/api/summary/dashboard?days=7")
        main = get("/api/home?days=7")
        assert main["total"]["ad_spend"] == known and not main["total"]["ads_complete"] and main["total"]["drr"] is None
        assert common["totals"]["ad_spend_known"] == known and common["totals"]["drr"] is None
    """)


def test_no_orders_anywhere_keeps_known_spend():
    """agents-hq#352: заказов нет ни у одного магазина — «от 500» не пропадает из общей аналитики."""
    a, b, usd = spent(500, known=False), spent(None, known=False), spent(70)
    shops = [bare(1, "А", d=a), bare(2, "Б", d=b), bare(3, "В", "KZT", usd), bare(4, "Г")]
    out = dashboard_all.merge([(s, s["d"]) for s in shops])
    t = out["totals"]
    assert out["ads_only"] and (t["ad_spend"], t["ad_spend_known"]) == (500, 500)
    assert not t["ads_known"] and not t["known"] and out["profit_incomplete"] and len(out["excluded"]) == 4
    assert all(t[k] is None for k in ("orders_sum", "orders_qty", "drr", "profit", "sales_sum"))
    days = {r["day"]: r["ad_spend_known"] for r in out["current"]}
    assert days[D2] == 500 and sum(days.values()) == 500  # остальные дни — подтверждённые нули
    assert all(r["orders_sum"] is None and r["drr"] is None for r in out["current"])
    assert set(out["delta"].values()) == {None} and not {"stock", "products", "low_stock"} & set(out)
    assert home.total(shops)["ad_spend"] == 500
    # подтверждённый ноль — не «неизвестно»; без рекламных данных и в чужой валюте — только список не вошедших
    zero = dashboard_all.merge([(shops[0], spent(0, known=False))])
    assert zero["totals"]["ad_spend_known"] == 0 and not zero["totals"]["ads_known"]
    for s, d in ((shops[3], None), (shops[2], usd), (shops[0], dashboard.build([], [], {}, 7, date(2026, 12, 28), sales_known=set(), ads_known=set()))):
        assert set(dashboard_all.merge([(s, d)])) == {"excluded"}


def test_api_without_any_orders_keeps_spend_and_days(tmp_path):
    scenario(tmp_path, """
        from sqlalchemy import delete
        from app.db import Session
        from app.models import DataDay, SaleDay
        before = get("/api/summary?days=7")
        rub = [s for s in before["shops"] if (s["currency"] or "RUB") == "RUB"]
        known = round(sum(s["totals"]["ad_spend_known"] or 0 for s in rub), 2)
        by_day = {r["day"]: r["ad_spend"] for r in before["daily"] if r["ad_spend"] is not None}
        assert known and by_day
        async def no_orders():
            async with Session() as s:
                for shop in before["shops"]:
                    await s.execute(delete(SaleDay).where(SaleDay.seller_id == shop["id"]))
                    await s.execute(delete(DataDay).where(DataDay.seller_id == shop["id"], DataDay.source == "sales"))
                    for d in [r["day"] for r in before["daily"]]:
                        s.add(DataDay(seller_id=shop["id"], source="sales", day=d, complete=False, note="не получен"))
                await s.commit()
        asyncio.run(no_orders())
        brief = get("/api/summary?days=7")
        t = brief["totals"]
        assert t["ad_spend"] == t["ad_spend_known"] == known and t["orders_sum"] is None and t["drr"] is None and t["profit"] is None
        assert {r["day"]: r["ad_spend"] for r in brief["daily"]} == by_day
        assert all(r["orders_sum"] is None and not r["ads_complete"] for r in brief["daily"])
        common = get("/api/summary/dashboard?days=7")
        assert common["ads_only"] and common["totals"]["ad_spend_known"] == known and common["totals"]["drr"] is None
        assert {r["day"]: r["ad_spend_known"] for r in common["current"] if r["ad_spend_known"] is not None} == by_day
        main = get("/api/home?days=7")
        assert main["total"]["ad_spend"] == known and not main["total"]["ads_complete"] and main["total"]["drr"] is None
    """)



@pytest.mark.parametrize("collect", [runner.sync_seller, runner.pace_seller])
def test_today_without_own_day_blocks_spending(maker, collect):  # noqa: F811
    """agents-hq#339: кампания пропала из ответа, потом ответила без записи за сегодня — это не расход 0 ₽:
    повышения и пополнения нет, пока WB не пришлёт сегодняшний день (явный ноль годится)."""
    AdsWB.groups, AdsWB.spend = {9: [1]}, {(1, 1001, D(1)): 100}

    async def go():
        async with maker() as s:
            x = await _seller(s)

            async def check():
                items = (await s.scalars(select(Item).execution_options(populate_existing=True))).all()
                ds = dayspend.day_spend(items, D(0))
                return bool(ds.blocks_raise(1001, None)), await budget_runner.unconfirmed_adverts(s, x.id), items[0].spend_today
            AdsWB.omit = {1}
            await runner.sync_seller(s, x)
            AdsWB.omit = set()
            for _ in range(2):  # ответ без сегодняшнего дня и его повтор
                await collect(s, x)
                assert await check() == (True, {1}, None)
            AdsWB.spend[(1, 1001, D(0))] = 0
            await runner.sync_seller(s, x)
            assert await check() == (False, set(), 0)
    run(go())
