"""Логика, которая тратит деньги: автопилот ставок, пополнения бюджетов, потолок расхода, стоп-кран, откат.

Своя временная база SQLite; WB, Telegram и шифрование подменены — в сеть тесты не ходят.
"""
import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app import budget_runner, notify, runner
from app.config import settings
from app.models import Base, BidChange, BudgetRule, BudgetTopup, CapPause, Decision, Item, Product, Seller
from app.wb_client import WBError, WBNetworkError


def run(coro):
    return asyncio.run(coro)


class FakeWB:
    def __init__(self, *a, **kw):
        FakeWB.calls = getattr(FakeWB, "calls", [])
        self.fail_deposit = FakeWB.fail_deposit

    async def set_bid(self, advert_id, nm_id, placement, bid):
        FakeWB.calls.append(("bid", advert_id, nm_id, placement, bid))

    async def budgets(self, ids):
        return {i: 100.0 for i in ids}

    async def balance(self):
        return {"net": 100000, "balance": 100000, "bonus": 0}

    async def deposit(self, advert_id, amount, source):
        FakeWB.calls.append(("deposit", advert_id, amount))
        if self.fail_deposit:
            raise self.fail_deposit
        return 100.0 + amount

    async def pause(self, advert_id):
        FakeWB.calls.append(("pause", advert_id))

    async def start(self, advert_id):
        FakeWB.calls.append(("start", advert_id))


@pytest.fixture
def env(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/t.db")
    maker = async_sessionmaker(engine, expire_on_commit=False)

    async def init():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
    run(init())
    FakeWB.calls, FakeWB.fail_deposit = [], None
    for mod in (runner, budget_runner):
        monkeypatch.setattr(mod, "WBClient", FakeWB)
        monkeypatch.setattr(mod, "decrypt", lambda x: "token")
    sent = []

    async def fake_send(text, **kw):
        sent.append(text)
    monkeypatch.setattr(notify, "send", fake_send)
    object.__setattr__(settings, "dry_run", False)
    yield maker, sent
    object.__setattr__(settings, "dry_run", True)
    run(engine.dispose())


async def _seller(s, **kw):
    seller = Seller(name="Тест", token_enc="x", autopilot=True, **kw)
    s.add(seller)
    await s.flush()
    return seller


def _item(seller_id, **kw):
    d = dict(seller_id=seller_id, advert_id=1, nm_id=10, placement="combined", status=9, payment_type="cpm",
             bid=500.0, min_bid=100.0, views=5000, clicks=100, orders=0, spend=3000.0, revenue=0.0, spend_today=0.0)
    d.update(kw)
    if d.get("spend_today") is not None:  # расход получен сегодня (МСК) — иначе он считается неизвестным
        d.setdefault("spend_day", runner.msk_now().date().isoformat())
        d.setdefault("spend_at", datetime.now(timezone.utc))
    return Item(**d)


# ---------- автопилот ставок ----------

def test_bid_changes_at_most_hourly(env):
    """«100 кликов без заказов — снижаем»: первый цикл применяет, следующий через 10 минут — нет."""
    maker, _ = env

    async def go():
        async with maker() as s:
            seller = await _seller(s)
            s.add(Product(seller_id=seller.id, nm_id=10, ai_enabled=True, margin=300))
            s.add(_item(seller.id))
            await s.commit()
            await runner.decide_seller(s, seller)
            first = len([c for c in FakeWB.calls if c[0] == "bid"])
            await runner.decide_seller(s, seller)
            second = len([c for c in FakeWB.calls if c[0] == "bid"])
            d = (await s.scalars(select(Decision).order_by(Decision.id.desc()))).first()
            return first, second, d
    first, second, d = run(go())
    assert first == 1 and second == 1
    assert "Не применено" in d.reason and d.status == "proposed"


def test_manual_change_freezes_position(env):
    maker, _ = env

    async def go():
        async with maker() as s:
            seller = await _seller(s)
            s.add(Product(seller_id=seller.id, nm_id=10, ai_enabled=True, margin=300))
            s.add(_item(seller.id))
            s.add(BidChange(seller_id=seller.id, advert_id=1, nm_id=10, placement="combined", old_bid=400, new_bid=500,
                            source="external", created_at=datetime.now(timezone.utc) - timedelta(hours=2)))
            await s.commit()
            await runner.decide_seller(s, seller)
            return [c for c in FakeWB.calls if c[0] == "bid"]
    assert run(go()) == []


def test_unknown_spend_does_not_raise_bids(env):
    """WB не прислал расход за сегодня — по товару с бюджетом ставку не трогаем (раньше читалось как 0 ₽ и ставки росли)."""
    maker, _ = env

    async def go():
        async with maker() as s:
            seller = await _seller(s)
            s.add(Product(seller_id=seller.id, nm_id=10, ai_enabled=True, margin=300, daily_budget=1000))
            s.add(_item(seller.id, spend_today=None, orders=10, revenue=20000, bid=150))
            await s.commit()
            await runner.decide_seller(s, seller)
            return (await s.scalars(select(Decision))).all()
    assert run(go()) == []


def test_halted_cabinet_sends_nothing(env):
    maker, _ = env

    async def go():
        async with maker() as s:
            seller = await _seller(s, halted=True)
            s.add(Product(seller_id=seller.id, nm_id=10, ai_enabled=True, margin=300))
            s.add(_item(seller.id))
            await s.commit()
            n = await runner.decide_seller(s, seller)
            return n
    assert run(go()) == 1  # совет есть
    assert FakeWB.calls == []  # но в WB ничего не ушло


def test_cabinet_cap_drops_bids_pauses_and_resumes(env):
    maker, sent = env

    async def go():
        async with maker() as s:
            seller = await _seller(s, daily_cap=1000)
            s.add(Product(seller_id=seller.id, nm_id=10, ai_enabled=True, margin=300))
            s.add(_item(seller.id, spend_today=1200, orders=10, revenue=20000))
            # ставку меняли 10 минут назад — но потолок идёт в обход паузы
            s.add(BidChange(seller_id=seller.id, advert_id=1, nm_id=10, placement="combined", old_bid=400, new_bid=500,
                            source="auto", created_at=datetime.now(timezone.utc) - timedelta(minutes=10)))
            await s.commit()
            await runner.decide_seller(s, seller)
            await runner.enforce_cap(s, seller)
            await runner.enforce_cap(s, seller)  # повторно ту же кампанию не трогаем
            # «наступили новые сутки»: пауза вчерашняя — запускаем
            cp = (await s.scalars(select(CapPause))).one()
            cp.day = "2000-01-01"
            seller.daily_cap = None
            await s.commit()
            await runner.enforce_cap(s, seller)
            return [c[:2] if c[0] != "bid" else (c[0], c[4]) for c in FakeWB.calls]
    calls = run(go())
    assert ("bid", 100.0) in calls
    assert calls.count(("pause", 1)) == 1 and ("start", 1) in calls
    assert any("Потолок" in t for t in sent)


def test_rollback_plan(env):
    maker, _ = env
    t0 = datetime.now(timezone.utc) - timedelta(hours=5)

    async def go():
        async with maker() as s:
            seller = await _seller(s)
            s.add(_item(seller.id, bid=700))
            s.add(BidChange(seller_id=seller.id, advert_id=1, nm_id=10, placement="combined", old_bid=300, new_bid=500,
                            source="auto", created_at=t0))
            s.add(BidChange(seller_id=seller.id, advert_id=1, nm_id=10, placement="combined", old_bid=500, new_bid=700,
                            source="auto", created_at=t0 + timedelta(hours=2)))
            await s.commit()
            return (await runner.rollback_plan(s, seller.id, t0 + timedelta(hours=1)),
                    await runner.rollback_plan(s, seller.id, t0 - timedelta(hours=1)))
    mid, before = run(go())
    assert mid[0]["then"] == 500 and mid[0]["now"] == 700
    assert before[0]["then"] == 300


def test_hold_reason():
    t = datetime.now(timezone.utc)
    assert runner.hold_reason({}, t, False) == ""
    assert "мин назад" in runner.hold_reason({"ours": t - timedelta(minutes=20)}, t, False)
    assert runner.hold_reason({"ours": t - timedelta(minutes=20)}, t, True) == ""  # снижение ради денег
    assert "вручную" in runner.hold_reason({"external": t - timedelta(hours=1)}, t, True)
    assert runner.hold_reason({"external": t - timedelta(hours=7)}, t, False) == ""


# ---------- пополнения бюджетов ----------

async def _budget_case(s, **seller_kw):
    seller = await _seller(s, **seller_kw)
    s.add(_item(seller.id))
    s.add(BudgetRule(seller_id=seller.id, advert_id=1, enabled=True, threshold=500, amount=1000, daily_cap=3000, source=1))
    await s.commit()
    return seller


def test_topup_needs_autopilot(env):
    maker, _ = env

    async def go():
        async with maker() as s:
            seller = await _budget_case(s)
            seller.autopilot = False
            await s.commit()
            return await budget_runner.topup_seller(s, seller)
    assert run(go()) == 0 and FakeWB.calls == []


def test_topup_network_failure_is_counted_and_not_repeated(env):
    """Ответ WB не дошёл: пополнение «исход неизвестен», в лимите учтено, через 10 минут не повторяется."""
    maker, sent = env
    FakeWB.fail_deposit = WBNetworkError("timeout")

    async def go():
        async with maker() as s:
            seller = await _budget_case(s)
            await budget_runner.topup_seller(s, seller)
            await budget_runner.topup_seller(s, seller)
            rows = (await s.scalars(select(BudgetTopup))).all()
            return rows, await budget_runner.topped_today(s, seller.id, 1)
    rows, topped = run(go())
    assert [r.status for r in rows] == ["unknown"]
    assert topped == 1000
    assert len([c for c in FakeWB.calls if c[0] == "deposit"]) == 1
    assert any("Исход неизвестен" in t for t in sent)


def test_topup_wb_error_is_failed(env):
    maker, _ = env
    FakeWB.fail_deposit = WBError("WB 400")

    async def go():
        async with maker() as s:
            seller = await _budget_case(s)
            await budget_runner.topup_seller(s, seller)
            return (await s.scalars(select(BudgetTopup))).one().status
    assert run(go()) == "failed"


def test_topup_stops_at_cabinet_cap_and_unknown_spend(env):
    maker, _ = env

    async def go():
        async with maker() as s:
            seller = await _budget_case(s, daily_cap=1000)
            it = (await s.scalars(select(Item))).one()
            it.spend_today = 1500
            await s.commit()
            a = await budget_runner.topup_seller(s, seller)
            it.spend_today = None
            await s.commit()
            b = await budget_runner.topup_seller(s, seller)
            return a, b
    assert run(go()) == (0, 0) and FakeWB.calls == []


def test_topup_ok_is_committed_per_row(env):
    maker, _ = env

    async def go():
        async with maker() as s:
            seller = await _budget_case(s)
            await budget_runner.topup_seller(s, seller)
        async with maker() as s2:  # другая сессия видит запись: она сохранена, а не висит в транзакции
            return (await s2.scalars(select(BudgetTopup))).one()
    row = run(go())
    assert row.status == "done" and row.budget_after == 1100


# ---------- P0 #214, п. 4: неизвестный баланс, незавершённый запрос, повтор после таймаута ----------
def test_unknown_balance_no_deposit(env, monkeypatch):
    maker, _ = env

    async def no_balance(self):
        return {}  # WB не вернул поля баланса
    monkeypatch.setattr(FakeWB, "balance", no_balance)

    async def go():
        async with maker() as s:
            seller = await _budget_case(s)
            return await budget_runner.topup_seller(s, seller)
    assert run(go()) == 0 and not [c for c in FakeWB.calls if c[0] == "deposit"]


def test_balance_request_failure_no_deposit(env, monkeypatch):
    maker, _ = env

    async def boom(self):
        raise WBNetworkError("timeout")
    monkeypatch.setattr(FakeWB, "balance", boom)

    async def go():
        async with maker() as s:
            seller = await _budget_case(s)
            with pytest.raises(WBNetworkError):
                await budget_runner.topup_seller(s, seller)
    run(go())
    assert not [c for c in FakeWB.calls if c[0] == "deposit"]


@pytest.mark.parametrize("status", ["unknown", "pending"])
def test_no_repeat_deposit_after_timeout_even_after_an_hour(env, status):
    """Таймаут (или обрыв процесса) — WB мог принять платёж. Через час и позже автоматического повтора нет."""
    maker, _ = env

    async def go():
        async with maker() as s:
            seller = await _budget_case(s)
            s.add(BudgetTopup(seller_id=seller.id, advert_id=1, amount=1000, source=1, status=status,
                              created_at=datetime.now(timezone.utc) - timedelta(hours=3)))
            await s.commit()
            return await budget_runner.topup_seller(s, seller)
    assert run(go()) == 0 and not [c for c in FakeWB.calls if c[0] == "deposit"]


def test_timeout_then_retry_single_deposit(env):
    maker, _ = env
    FakeWB.fail_deposit = WBNetworkError("timeout")

    async def go():
        async with maker() as s:
            seller = await _budget_case(s)
            await budget_runner.topup_seller(s, seller)
            FakeWB.fail_deposit = None  # WB ожил; прошло больше часа
            for r in (await s.scalars(select(BudgetTopup))).all():
                r.created_at = datetime.now(timezone.utc) - timedelta(hours=2)
            await s.commit()
            await budget_runner.topup_seller(s, seller)
    run(go())
    assert len([c for c in FakeWB.calls if c[0] == "deposit"]) == 1
