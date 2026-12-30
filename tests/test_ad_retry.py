"""agents-hq#386: незакрытые пропуски старых окон рекламы догружаются повторно. Только синтетика."""
import time
from datetime import date, datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app import ad_retry, coverage, runner, wb_client
from app.models import AdCampaignDay, AdDay, AdGap, AdRetry, AppSetting, DataDay, Seller
from app.wb_client import WBError, WBLimited, WBWait
from tests.test_ad_history import raw, run, setup
from tests.test_history import D, AdsWB, _day, _seller, maker  # noqa: F401

TODAY = date(2026, 12, 30)
BEGIN = (TODAY - timedelta(days=29)).isoformat()  # начало окна основной синхронизации


def ago(n):
    return (TODAY - timedelta(days=n)).isoformat()


class WB:
    def __init__(self, *answers):
        self.answers, self.asked = list(answers), []

    async def fullstats(self, ids, begin, end):
        self.asked.append((ids, begin, end))
        a = self.answers.pop(0) if self.answers else []
        if isinstance(a, Exception):
            raise a
        return a


def clock(monkeypatch, hours=0):
    t = datetime(2026, 12, 30, tzinfo=timezone.utc) + timedelta(hours=hours)
    monkeypatch.setattr(ad_retry, "now", lambda: t)


async def owe(m, *pairs, seller=1):
    """Пропуски (сколько дней назад, кампания) с отметками неполных дней."""
    async with m() as s:
        s.add_all([AdGap(seller_id=seller, advert_id=a, day=ago(n)) for n, a in pairs])
        for n in {n for n, _ in pairs}:
            s.add(DataDay(seller_id=seller, source="ads", day=ago(n), complete=False, note="WB не прислал часть"))
        await s.commit()


async def cycle(m, wb, seller=1):
    """Один проход на новой сессии — как после перезапуска."""
    async with m() as s:
        got = await ad_retry.fetch(s, seller, wb, BEGIN, TODAY.isoformat())
        await ad_retry.apply(s, seller, got, TODAY.isoformat())
        await s.commit()


async def state(m, seller=1):
    async with m() as s:
        owed = {(r.day, r.advert_id) for r in await s.scalars(select(AdGap).where(AdGap.seller_id == seller))}
        spend: dict = {}
        for r in await s.scalars(select(AdDay).where(AdDay.seller_id == seller)):
            spend[r.day] = spend.get(r.day, 0) + r.spend
        done = {r.day for r in await s.scalars(select(DataDay).where(DataDay.seller_id == seller, DataDay.complete))}
    return owed, spend, done


def test_retry_closes_gap_only_by_its_day_without_double_count(tmp_path, monkeypatch):
    m = setup(tmp_path)
    clock(monkeypatch)

    async def go():
        await owe(m, (40, 2), (41, 2))
        other = raw(2, ago(39), 10, 999)  # ответ без нужных дней: ничего не пишем и не закрываем
        wb = WB([other])
        await cycle(m, wb)
        assert wb.asked == [([2], ago(41), ago(40))]
        assert await state(m) == ({(ago(40), 2), (ago(41), 2)}, {}, set())

        clock(monkeypatch, 5)
        await cycle(m, wb)  # пауза ещё идёт
        assert len(wb.asked) == 1

        clock(monkeypatch, 7)  # поздняя частичная загрузка: пришёл один день из двух
        wb.answers = [[raw(2, ago(40), 10, 200)]]
        await cycle(m, wb)
        assert await state(m) == ({(ago(41), 2)}, {ago(40): 200}, {ago(40)})

        clock(monkeypatch, 40)  # подтверждённый ноль
        wb.answers = [[{"advertId": 2, "days": [{"date": ago(41)}]}]]
        await cycle(m, wb)
        assert await state(m) == (set(), {ago(40): 200}, {ago(40), ago(41)})
        await cycle(m, wb)
        assert len(wb.asked) == 3  # пропусков нет — запросов нет
    run(go())


def test_known_spend_survives_and_missing_product_keeps_gap(tmp_path, monkeypatch):
    m = setup(tmp_path)
    clock(monkeypatch)

    async def go():
        d = ago(50)
        async with m() as s:
            s.add(AdCampaignDay(seller_id=1, advert_id=2, nm_id=11, day=d, spend=40))
            s.add(AdDay(seller_id=1, nm_id=11, day=d, spend=40))
            await s.commit()
        await owe(m, (50, 2))
        await cycle(m, WB([raw(2, d, 10, 100)]))  # товара 11 с известным расходом нет
        assert await state(m) == ({(d, 2)}, {d: 140}, set())
        clock(monkeypatch, 7)
        full = raw(2, d, 10, 100)
        full["days"] += raw(2, d, 11, 40)["days"]
        await cycle(m, WB([full]))
        assert await state(m) == (set(), {d: 140}, {d})
    run(go())


def test_limits_age_window_campaigns_and_other_shop(tmp_path, monkeypatch):
    m = setup(tmp_path)
    clock(monkeypatch)

    async def go():
        await owe(m, (181, 1), (10, 1))  # старше 180 дней и внутри основного окна — не наши
        wb = WB()
        await cycle(m, wb)
        assert wb.asked == []
        await owe(m, (180, 2), (150, 3), (149, 4))
        await owe(m, *[(100, a) for a in range(100, 160)])
        await cycle(m, wb)
        assert wb.asked[-1] == ([2, 3], ago(180), ago(150))  # окно не длиннее 31 дня
        await cycle(m, wb)  # первые ждут паузу — очередь переходит дальше
        assert wb.asked[-1][0][0] == 4 and len(wb.asked[-1][0]) <= 50
        await cycle(m, wb)
        await cycle(m, wb)
        asked = [a for ids, *_ in wb.asked for a in ids]
        assert sorted(asked) == [2, 3, 4, *range(100, 160)]  # все по разу, никто не застрял и не повторён
        await cycle(m, wb)
        assert len(wb.asked) == 4
        await cycle(m, wb, seller=2)
        assert len(wb.asked) == 4  # чужие пропуски другому кабинету не достаются
    run(go())


def test_long_unavailable_source_backs_off_and_waiting_is_not_an_attempt(tmp_path, monkeypatch):
    m = setup(tmp_path)

    async def go():
        await owe(m, (60, 7))
        clock(monkeypatch)
        await cycle(m, WB(WBWait("окно закрыто")))
        async with m() as s:
            assert not (await s.scalars(select(AdRetry))).all()
        wb = WB(*[WBError("недоступно")] * 100)
        for hour in range(0, 24 * 90, 3):  # три месяца проходов каждые три часа
            clock(monkeypatch, hour)
            await cycle(m, wb)
        assert 10 < len(wb.asked) < 25
        assert (await state(m))[0] == {(ago(60), 7)}
        wb.answers = [[raw(7, ago(60), 10, 5)]]  # источник ожил — пропуск закрывается
        clock(monkeypatch, 24 * 100)
        await cycle(m, wb)
        assert (await state(m))[0] == set()
    run(go())


def test_day_with_two_campaigns_stays_incomplete_until_both(tmp_path, monkeypatch):
    m = setup(tmp_path)
    clock(monkeypatch)

    async def go():
        await owe(m, (45, 1), (45, 2))
        await cycle(m, WB([raw(1, ago(45), 10, 30)]))
        owed, spend, done = await state(m)
        assert owed == {(ago(45), 2)} and spend == {ago(45): 30} and not done
        async with m() as s:
            _, gaps = await coverage.known_days(s, 1, "ads", ago(45), ago(45))
        assert "кампании 2" in str(gaps)
    run(go())


@pytest.mark.parametrize("listed", [True, False])  # и когда кампаний в списке WB уже нет
def test_sync_retries_old_gap_of_finished_campaign(maker, listed):
    """Через runner.sync_seller: старый пропуск закрывается обычным проходом, сбой повтора синхронизацию не роняет."""
    day = D(40)

    class Flaky(AdsWB):
        fail = True

        async def fullstats(self, ids, begin, end):
            if end == day and Flaky.fail:
                raise ValueError("кривой ответ")
            return await super().fullstats(ids, begin, end)

    async def go():
        AdsWB.groups = {9: [1]} if listed else {}
        AdsWB.spend = {(1, 1001, D(1)): 10, (7, 1007, day): 300}
        async with maker() as s:
            x = await _seller(s)
            sid = x.id
            s.add_all([AdGap(seller_id=sid, advert_id=7, day=day),
                       AppSetting(key=f"ads_history:{sid}", value=D(200))])  # первичная история уже набрана
            s.add(DataDay(seller_id=sid, source="ads", day=day, complete=False, note="x"))
            await s.commit()
        runner.WBClient = Flaky
        async with maker() as s:
            await runner.sync_seller(s, await s.get(Seller, sid))
        async with maker() as s:
            row = (await s.scalars(select(AdRetry))).one()
            assert row.tries == 1 and (await s.scalars(select(AdGap))).one()
            row.next_at = 0
            await s.commit()
        Flaky.fail = False
        async with maker() as s:
            await runner.sync_seller(s, await s.get(Seller, sid))
        async with maker() as s:
            assert not (await s.scalars(select(AdGap))).all() and not (await s.scalars(select(AdRetry))).all()
            assert await _day(s, sid, day) == 300
            assert (await s.get(DataDay, (sid, "ads", day))).complete
    run(go())


# ---- agents-hq#391: недоступное окно первичной истории и старые отметки ----

class Only:
    """Отвечает на любой запрос одним и тем же: список или исключение."""

    def __init__(self, result):
        self.result, self.asked = result, []

    async def fullstats(self, ids, begin, end):
        self.asked.append((ids, begin, end))
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


async def older(m, wb, monkeypatch, hours):
    monkeypatch.setattr(runner, "now", lambda: datetime(2026, 12, 30, tzinfo=timezone.utc) + timedelta(hours=hours))
    count = {"adverts": [{"status": 9, "advert_list": [{"advertId": 101}]}]}
    async with m() as s:  # новая сессия на каждый проход — как после перезапуска
        past = await runner._older_stats(s, 1, wb, count, {101: 9}, TODAY.isoformat())
        if past:
            await runner.ad_history.store(s, 1, past[0], past[3], [], past[1], past[2], TODAY.isoformat(), backfill=True)
        await s.commit()
        mark = await s.get(AppSetting, "ads_history:1")
    return past, mark.value if mark else None


@pytest.mark.parametrize("error", [WBError("500"), ValueError("кривой ответ")])
def test_unavailable_window_is_deferred_after_bounded_tries(tmp_path, monkeypatch, error):
    m = setup(tmp_path)

    async def go():
        bad = Only(error)
        for _ in range(20):  # проходы подряд: пауза не даёт долбить WB и быстро сдаться
            assert await older(m, bad, monkeypatch, 0) == (None, None)
        assert len(bad.asked) == 1
        await older(m, bad, monkeypatch, 1)
        past, mark = await older(m, bad, monkeypatch, 3)
        first = bad.asked[0][1:]
        assert len(bad.asked) == runner.OLDER_TRIES and mark == first[0] and past[1:3] == first
        owed, _, done = await state(m)
        assert len(owed) == 31 and not done  # пробелы явные, ни один день не полный
        nxt, _ = await older(m, Only([]), monkeypatch, 4)  # история идёт дальше без задержки
        assert nxt[2] < first[0]
        async with m() as s:
            assert await s.get(AppSetting, "ads_history_fail:1") is None
        clock(monkeypatch, 5)  # отложенное догружает обычный повтор
        wb = WB([], [raw(101, first[1], 10, 70)])  # сначала спросят более старое окно (пустой ответ выше)
        await cycle(m, wb)
        await cycle(m, wb)
        assert wb.asked[1][2] == first[1]
        owed, spend, done = await state(m)
        assert (first[1], 101) not in owed and spend == {first[1]: 70} and first[1] in done
    run(go())


@pytest.mark.parametrize("error", [WBWait("рано"), WBLimited("лимит")])
def test_limit_waiting_never_skips_window(tmp_path, monkeypatch, error):
    m = setup(tmp_path)

    async def go():
        wb = Only(error)
        for hour in range(0, 200, 10):
            assert await older(m, wb, monkeypatch, hour) == (None, None)
        assert len(wb.asked) == 20 and not (await state(m))[0]
    run(go())


def test_legacy_mark_is_requested_kept_until_confirmed_and_not_doubled(tmp_path, monkeypatch):
    m = setup(tmp_path)
    clock(monkeypatch)

    async def go():
        d, general, mark = ago(45), ago(46), "WB не прислал статистику кампании 2"
        async with m() as s:
            s.add(Seller(name="Второй", token_enc="x"))
            s.add(AdDay(seller_id=1, nm_id=11, day=d, spend=40))
            s.add(AdCampaignDay(seller_id=1, advert_id=2, nm_id=11, day=d, spend=40))
            for sid in (1, 2):
                s.add(DataDay(seller_id=sid, source="ads", day=d, complete=False, note=mark))
            s.add(DataDay(seller_id=1, source="ads", day=general, complete=False,
                          note="WB не прислал статистику части кампаний (2)"))
            await s.commit()
        wb = WB()
        await cycle(m, wb)  # ответа нет — отметка остаётся и переезжает в очередь
        assert wb.asked == [([2], d, d)]
        assert await state(m) == ({(d, 2)}, {d: 40}, set())

        clock(monkeypatch, 7)
        await cycle(m, WB([raw(2, d, 11, 40)]))
        assert await state(m) == (set(), {d: 40}, {d})  # общая отметка без номера так и осталась неполной
        again = WB()
        await cycle(m, again)
        assert again.asked == [] and (await state(m))[1] == {d: 40}
        async with m() as s:
            other = await s.get(DataDay, (2, "ads", d))
            assert (other.complete, other.note) == (False, mark)
        assert await state(m, seller=2) == (set(), {}, set())
    run(go())


@pytest.mark.parametrize("error", [WBWait("рано"), WBLimited("лимит")])
def test_retry_limit_is_not_an_attempt(tmp_path, monkeypatch, error):
    """agents-hq#402: ожидание лимита не растит паузу — спрашиваем в первый же проход после него."""
    m = setup(tmp_path)
    clock(monkeypatch)

    async def go():
        await owe(m, (76, 101))
        wb = WB(error, error, [raw(101, ago(76), 10, 70)])
        for passes in (1, 2):  # каждый проход — не больше одного запроса
            await cycle(m, wb)
            assert len(wb.asked) == passes
            assert await state(m) == ({(ago(76), 101)}, {}, set())
            async with m() as s:
                assert (await s.scalars(select(AdRetry))).all() == []
        await cycle(m, wb)  # лимит снят: то же время, без паузы
        assert await state(m) == (set(), {ago(76): 70}, {ago(76)})
    run(go())


def test_retry_keeps_earlier_backoff_while_limited(tmp_path, monkeypatch):
    m = setup(tmp_path)

    async def rows():
        async with m() as s:
            return [(r.tries, r.next_at) for r in await s.scalars(select(AdRetry))]

    async def go():
        await owe(m, (76, 101))
        clock(monkeypatch)
        await cycle(m, WB(WBError("500")))  # настоящая ошибка — пауза
        before = await rows()
        assert before == [(1, ad_retry.now().timestamp() + ad_retry.FIRST_PAUSE)]
        clock(monkeypatch, 7)
        await cycle(m, WB(WBLimited("лимит")))
        assert await rows() == before
        await cycle(m, WB(WBError("500")))
        assert await rows() == [(2, ad_retry.now().timestamp() + 2 * ad_retry.FIRST_PAUSE)]
    run(go())


def test_retry_real_client_under_penalty_sends_nothing(tmp_path, monkeypatch):
    """Настоящий WBClient при действующем запрете WB бросает WBLimited до HTTP."""
    m = setup(tmp_path)
    clock(monkeypatch)
    client = wb_client.WBClient("synthetic-token", 1)
    method, path, _ = wb_client.ENDPOINTS["fullstats"]
    group = wb_client.LIMIT_GROUP.get("fullstats", "fullstats")
    monkeypatch.setitem(wb_client._penalty, ("synthetic-token"[-16:], group), time.time() + 600)

    def no_http(*a, **kw):
        raise AssertionError("запрос не должен уходить")
    monkeypatch.setattr(wb_client.httpx, "AsyncClient", no_http)

    async def go():
        await owe(m, (76, 101))
        await cycle(m, client)
        assert await state(m) == ({(ago(76), 101)}, {}, set())
        async with m() as s:
            assert (await s.scalars(select(AdRetry))).all() == []
    run(go())
