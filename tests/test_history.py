"""P0, пп. 6–7: история рекламы по кампаниям, ротация ставок, страницы заказов и продаж. WB — заглушки."""
import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app import ad_history, coverage, runner, sales_runner, wb_client
from app.models import AdDay, AdLegacyDay, Base, DataDay, Item, SaleDay, Seller
from app.wb_client import WBClient, WBIncomplete

TODAY = runner.msk_now().date()
D = lambda n: (TODAY - timedelta(days=n)).isoformat()  # noqa: E731


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def maker(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/t.db")

    async def init():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
    run(init())
    for mod in (runner, sales_runner):
        monkeypatch.setattr(mod, "decrypt", lambda x: x)
        monkeypatch.setattr(mod, "WBClient", AdsWB)
    AdsWB.groups, AdsWB.spend, AdsWB.omit, AdsWB.asked = {}, {}, set(), []
    return async_sessionmaker(engine, expire_on_commit=False)


class AdsWB:
    """groups: {статус: [кампании]}; spend: {(кампания, товар, день): ₽}; omit — кампании, которых нет в ответе."""
    groups, spend, omit, asked = {}, {}, set(), []

    def __init__(self, *a, **kw):
        pass

    async def campaigns_count(self):
        return {"adverts": [{"status": st, "advert_list": [{"advertId": a, "changeTime": D(1) + "T10:00:00"} for a in ids]}
                            for st, ids in AdsWB.groups.items()]}

    async def adverts(self, ids):
        AdsWB.asked.append(list(ids))
        st = {a: s for s, g in AdsWB.groups.items() for a in g}
        return [{"id": a, "status": st[a], "bid_type": "unified", "nm_settings": [
            {"nm_id": 1000 + a, "bids_kopecks": {"search": 30000}}]} for a in ids]

    async def min_bids(self, *a):
        return {}

    async def fullstats(self, ids, begin, end):
        out = []
        for a in ids:
            if a in AdsWB.omit:
                continue
            days = [{"date": d, "apps": [{"nms": [{"nmId": nm, "sum": v, "views": 100, "clicks": 5}]}]}
                    for (adv, nm, d), v in AdsWB.spend.items() if adv == a and begin <= d <= end]
            out.append({"advertId": a, "days": days})
        return out


async def _seller(s, **kw):
    x = Seller(name="Синтетика", token_enc="t", **kw)
    s.add(x)
    await s.commit()
    return x


async def _day(s, sid, day):
    return await s.scalar(select(func.sum(AdDay.spend)).where(AdDay.seller_id == sid, AdDay.day == day))


# ---------- п. 6 ----------

def test_finished_campaign_keeps_yesterday_spend(maker):
    """Кампания перешла из 9 в 7: вчерашняя сумма остаётся 300, а не падает до 100. Повтор ничего не удваивает."""
    AdsWB.groups = {9: [1, 2]}
    AdsWB.spend = {(1, 1001, D(1)): 100, (2, 1002, D(1)): 200}

    async def go():
        async with maker() as s:
            x = await _seller(s)
            await runner.sync_seller(s, x)
            a = await _day(s, x.id, D(1))
            AdsWB.groups = {9: [1], 7: [2]}
            await runner.sync_seller(s, x)
            await runner.sync_seller(s, x)
            items = {i.advert_id for i in (await s.scalars(select(Item))).all()}
            return a, await _day(s, x.id, D(1)), items
    before, after, items = run(go())
    assert (before, after) == (300, 300)
    assert items == {1}  # ставки — только у живых кампаний


def test_finished_campaign_missing_from_answer_is_not_erased(maker):
    AdsWB.groups = {9: [1, 2]}
    AdsWB.spend = {(1, 1001, D(1)): 100, (2, 1002, D(1)): 200}

    async def go():
        async with maker() as s:
            x = await _seller(s)
            await runner.sync_seller(s, x)
            AdsWB.groups, AdsWB.omit = {9: [1, 2]}, {2}
            await runner.sync_seller(s, x)
            known, gaps = await coverage.known_days(s, x.id, "ads", D(7), D(1))
            return await _day(s, x.id, D(1)), known, gaps
    total, known, gaps = run(go())
    assert total == 300
    assert D(1) in gaps and "2" in gaps[D(1)] and D(2) in known  # пробел отмечен, прежние дни целы


def test_legacy_aggregate_is_kept_or_replaced_but_never_added(maker):
    async def go():
        async with maker() as s:
            x = await _seller(s)
            for n, v in ((3, 500), (2, 100)):  # агрегат до разбивки по кампаниям и его снимок
                s.add_all([AdDay(seller_id=x.id, nm_id=1, day=D(n), spend=v), AdLegacyDay(seller_id=x.id, nm_id=1, day=D(n), spend=v)])
            await s.commit()
            raw = [{"advertId": 7, "days": [{"date": d, "apps": [{"nms": [{"nmId": 1, "sum": v}]}]}
                                            for d, v in ((D(3), 200), (D(2), 100))]}]
            for _ in range(2):
                await ad_history.store(s, x.id, raw, [7], [7], D(5), D(0), D(0))
                await s.commit()
            return await _day(s, x.id, D(3)), await _day(s, x.id, D(2))
    assert run(go()) == (500, 100)


def test_history_is_loaded_back_for_the_whole_comparison(maker):
    AdsWB.groups = {9: [1]}
    AdsWB.spend = {(1, 1001, D(170)): 70, (1, 1001, D(1)): 10}

    async def go():
        async with maker() as s:
            x = await _seller(s)
            for _ in range(7):
                await runner.sync_seller(s, x)
            known, gaps = await coverage.known_days(s, x.id, "ads", D(180), D(1))
            return await _day(s, x.id, D(170)), len(known), gaps
    assert run(go()) == (70, 180, {})


def test_no_campaigns_is_confirmed_zero(maker):
    async def go():
        async with maker() as s:
            x = await _seller(s)
            await runner.sync_seller(s, x)
            return await coverage.known_days(s, x.id, "ads", D(7), D(0))
    known, gaps = run(go())
    assert len(known) == 7 and gaps == {D(0): "сутки ещё идут"}


# ---------- п. 7: ротация ----------

def test_sixty_active_campaigns_all_get_their_turn():
    st = {i: 9 for i in range(1, 61)} | {100 + i: 11 for i in range(5)}
    fresh, seen = {}, set()
    for step in range(3):
        got = runner.advert_batch(st, set(st), fresh=fresh)
        assert len(got) == 50 and len(set(got)) == 50
        seen |= set(got)
        for a in got:
            fresh[a] = datetime(2026, 1, 1, step + 1, tzinfo=timezone.utc)
    assert seen == set(st)  # и активные, и приостановленные


def test_rotation_survives_restart_and_is_shared_by_both_cycles(maker):
    AdsWB.groups = {9: list(range(1, 61))}

    async def go():
        async with maker() as s:
            x = await _seller(s)
            await runner.sync_seller(s, x)
            await runner.sync_seller(s, x)
            await runner.pace_seller(s, x)
            at = (await s.scalars(select(Item.bid_at))).all()
            return len(at), all(at)
    n, ok = run(go())
    assert n == 60 and ok
    assert set(AdsWB.asked[1]) >= set(range(51, 61))  # вторая порция начинается с тех, кого ещё не спросили


def test_stale_bid_is_never_raised(maker):
    from app.models import Decision, Product, RuleRow

    async def go(age_h):
        async with maker() as s:
            x = await _seller(s)
            s.add(RuleRow(seller_id=x.id, target_drr=50))
            s.add(Product(seller_id=x.id, nm_id=1, margin=900, buyout_pct=100))
            s.add(Item(seller_id=x.id, advert_id=1, nm_id=1, placement="combined", status=9, bid=200, min_bid=100, views=10000,
                       clicks=300, orders=30, spend=2000, revenue=60000,
                       bid_at=datetime.now(timezone.utc) - timedelta(hours=age_h),
                       spend_today=0.0, spend_day=runner.msk_now().date().isoformat(), spend_at=datetime.now(timezone.utc)))
            await s.commit()
            await runner.decide_seller(s, x)
            return [(d.old_bid, d.new_bid) for d in (await s.scalars(select(Decision).where(Decision.seller_id == x.id))).all()]
    fresh, stale = run(go(1)), run(go(9))
    assert fresh and fresh[0][1] > fresh[0][0]
    assert stale == []


# ---------- п. 7: страницы ----------

def _client(monkeypatch, pages, full=3):
    monkeypatch.setattr(wb_client, "STAT_FULL_PAGE", full)
    monkeypatch.setattr(wb_client, "FIN_PAGE", full)
    calls = []

    async def call(self, name, *, params=None, json=None, path_args=None):
        calls.append((params or json).get("dateFrom") if name != "fin_detailed" else json["rrdId"])
        page = pages[min(len(calls), len(pages)) - 1]
        if isinstance(page, Exception):
            raise page
        return page
    monkeypatch.setattr(WBClient, "_call", call)
    return WBClient("t" * 30, 1), calls


def test_orders_pages_and_boundary_duplicates(monkeypatch):
    r = lambda i, t: {"srid": f"o{i}", "lastChangeDate": f"2026-12-01T00:00:0{t}"}  # noqa: E731
    c, calls = _client(monkeypatch, [[r(1, 1), r(2, 2), r(3, 3)], [r(3, 3), r(4, 4), r(5, 5)], [r(5, 5)]])
    got = run(c.stat_orders("2026-11-01"))
    assert sorted(x["srid"] for x in got) == ["o1", "o2", "o3", "o4", "o5"]
    assert calls == ["2026-11-01", "2026-12-01T00:00:03", "2026-12-01T00:00:05"]


def test_stuck_cursor_is_an_error_not_a_short_answer(monkeypatch):
    page = [{"saleID": f"S{i}", "lastChangeDate": "2026-12-01"} for i in range(3)]
    c, calls = _client(monkeypatch, [page])
    with pytest.raises(WBIncomplete):
        run(c.stat_sales("2026-11-01"))
    assert len(calls) == 2


def test_finance_pages(monkeypatch):
    c, calls = _client(monkeypatch, [[{"rrdId": i} for i in (1, 2, 3)], [{"rrdId": 4}]])
    assert len(run(c.finance_report("a", "b"))) == 4 and calls == [0, 3]
    c, _ = _client(monkeypatch, [[{"rrdId": 3}] * 3])
    with pytest.raises(WBIncomplete):
        run(c.finance_report("a", "b"))


def test_incomplete_import_keeps_previous_sales(maker, monkeypatch):
    class SalesWB(AdsWB):
        fail = False

        async def stat_orders(self, d):
            if SalesWB.fail:
                raise WBIncomplete("неполная выгрузка")
            return [{"nmId": 1, "date": D(1), "priceWithDisc": 700, "srid": "a"}]

        async def stat_sales(self, d):
            return []

        async def stat_stocks(self):
            return []

        async def funnel_products(self, *a):
            return {}
    monkeypatch.setattr(sales_runner, "WBClient", SalesWB)

    async def go():
        async with maker() as s:
            x = await _seller(s)
            await sales_runner.sync_sales(s, x)
            SalesWB.fail = True
            with pytest.raises(WBIncomplete):
                await sales_runner.sync_sales(s, x)
            await s.rollback()
            total = await s.scalar(select(func.sum(SaleDay.orders_sum)))
            days = await s.scalar(select(func.count()).select_from(DataDay).where(DataDay.complete.is_(True)))
            return total, days
    total, days = run(go())
    assert total == 700 and days == 90
