"""agents-hq#337: полнота рекламной аналитики. Пропуск кампании или товара не делает день полным, известный расход
не пропадает, магазин вне общего итога делает общую долю неизвестной. Только синтетика."""
from datetime import date

from sqlalchemy import select

from app import coverage, dashboard, dashboard_all, home
from app.ad_history import store
from app.models import AdDay, AdGap, DataDay
from tests.harness import scenario
from tests.test_ad_history import raw, run, setup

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
        await load(m, [two_days(1, 10, 500), {"advertId": 2, "days": []}])  # WB ответил по ней: расхода не было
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
