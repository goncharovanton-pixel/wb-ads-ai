"""Единая финальная проверка ставки: чистая логика и все пути записи (ручной, авто, повтор, откат) на заглушке WB."""
import asyncio
from datetime import timedelta

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app import runner
from app.bidcheck import check_bid
from app.config import settings
from app.models import Base, Decision, Item, Product, RuleRow, Seller, now


def run(coro):
    return asyncio.run(coro)


def chk(**kw):
    base = dict(payment_type="cpm", current_bid=400, advice_old_bid=400, new_bid=440, min_bid=100,
                max_cpm=600, max_cpc=30)
    base.update(kw)
    return check_bid(**base)


# ---------- чистая логика ----------
def test_ok_shows_real_difference():
    v = chk()
    assert v.ok and v.diff == 40 and "400 → 440" in v.reason


def test_min_above_cap_exact_reason_synthetic():
    v = chk(min_bid=700, new_bid=450)  # минимум 700 при лимите 600 и ставке 400
    assert not v.ok and v.code == "min_over_cap"
    assert "700" in v.reason and "600" in v.reason and "400" in v.reason


def test_unknown_min_is_not_zero():
    for m in (None, 0, -1, float("nan")):
        v = chk(min_bid=m)
        assert not v.ok and v.code == "unknown_min"


def test_cap_and_floor_and_units():
    assert chk(new_bid=650).code == "over_cap"
    assert chk(new_bid=90).code == "under_min"
    assert chk(payment_type="cpc", current_bid=10, advice_old_bid=10, new_bid=31, min_bid=1).code == "over_cap"
    assert chk(payment_type="rub").code == "unit"
    for bad in (0, -5, None, float("inf"), "440"):
        assert chk(new_bid=bad).code == "unit"


def test_step_cpm_integer_cpc_kopecks():
    assert chk(new_bid=440.5).code == "step"
    assert chk(payment_type="cpc", current_bid=10, advice_old_bid=10, new_bid=11.505, min_bid=1).code == "step"
    assert chk(payment_type="cpc", current_bid=10, advice_old_bid=10, new_bid=11.5, min_bid=1).ok


def test_stale_and_old_advice():
    assert chk(current_bid=420).code == "stale"
    assert chk(current_bid=None).code == "stale"
    assert chk(advice_age_min=31).code == "old"


def test_noop_halted_dry_run_not_allowed_repeat():
    assert chk(new_bid=400).code == "noop"
    assert chk(halted=True).code == "halted"
    assert chk(dry_run=True).code == "dry_run"
    assert chk(allowed=False).code == "not_allowed"
    assert chk(status="applied").code == "repeat"


# ---------- пути записи на заглушке API ----------
class FakeWB:
    calls: list = []

    def __init__(self, *a, **k):
        pass

    async def set_bid(self, advert_id, nm_id, placement, rub):
        FakeWB.calls.append((advert_id, nm_id, placement, rub))


@pytest.fixture
def env(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/t.db")
    maker = async_sessionmaker(engine, expire_on_commit=False)

    async def init():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
    run(init())
    FakeWB.calls = []
    monkeypatch.setattr(runner, "WBClient", FakeWB)
    monkeypatch.setattr(runner, "decrypt", lambda t: t)
    object.__setattr__(settings, "dry_run", False)
    yield maker
    object.__setattr__(settings, "dry_run", True)
    run(engine.dispose())


async def setup(s, *, bid=400, min_bid=100, ai=True, autopilot=True, max_cpm=600):
    seller = Seller(name="x", token_enc="x", autopilot=autopilot)
    s.add(seller)
    await s.flush()
    s.add(RuleRow(seller_id=seller.id, max_cpm=max_cpm))
    s.add(Product(seller_id=seller.id, nm_id=1, ai_enabled=ai))
    s.add(Item(seller_id=seller.id, advert_id=7, nm_id=1, placement="search", payment_type="cpm",
               bid=bid, min_bid=min_bid, status=9,
               # свежий подтверждённый расход: без него повышать нельзя
               spend_today=0.0, spend_day=runner.msk_now().date().isoformat(), spend_at=now()))
    await s.flush()
    return seller


def decision(seller, new=440, old=400, **kw):
    return Decision(seller_id=seller.id, advert_id=7, nm_id=1, placement="search", payment_type="cpm",
                    old_bid=old, new_bid=new, reason="тест", **kw)


def go(maker, source="user", **kw):
    async def f():
        async with maker() as s:
            seller = await setup(s, **{k: v for k, v in kw.items() if k in ("bid", "min_bid", "ai", "autopilot", "max_cpm")})
            d = decision(seller, **{k: v for k, v in kw.items() if k in ("new", "old")})
            s.add(d)
            await s.flush()
            if kw.get("halt"):
                seller.halted = True
            if kw.get("age"):
                d.created_at = now() - timedelta(minutes=kw["age"])
            await runner.apply_decision(s, seller, d, source=source)
            return d
    return run(f())


def test_manual_ok_sends_once(env):
    d = go(env)
    assert d.status == "applied" and FakeWB.calls == [(7, 1, "search", 440)]


def test_manual_min_over_cap_no_external_call(env):
    d = go(env, min_bid=700, max_cpm=600, new=450)
    assert d.status == "failed" and "700" in d.error and "600" in d.error
    assert FakeWB.calls == []


def test_unknown_min_no_external_call(env):
    d = go(env, min_bid=None)
    assert d.status == "failed" and "неизвестна" in d.error and FakeWB.calls == []


def test_stale_advice_rejected_not_sent(env):
    d = go(env, bid=420)  # в WB уже 420, совет считался от 400
    assert d.status == "rejected" and "устарел" in d.error and FakeWB.calls == []


def test_old_advice_rejected_not_sent(env):
    d = go(env, age=45)
    assert d.status == "rejected" and FakeWB.calls == []


def test_auto_path_needs_authority(env):
    assert go(env, source="auto", ai=False).status == "failed"
    assert go(env, source="auto", autopilot=False).status == "failed"
    assert FakeWB.calls == []
    assert go(env, source="auto").status == "applied" and len(FakeWB.calls) == 1


def test_halted_and_dry_run_block(env):
    assert go(env, halt=True).status == "failed" and FakeWB.calls == []
    object.__setattr__(settings, "dry_run", True)
    assert go(env).status == "failed" and FakeWB.calls == []


def test_repeat_does_not_resend(env):
    async def f():
        async with env() as s:
            seller = await setup(s)
            d = decision(seller)
            s.add(d)
            await s.flush()
            await runner.apply_decision(s, seller, d)
            await runner.apply_decision(s, seller, d)  # повтор того же решения
            return d
    d = run(f())
    assert d.status == "applied" and len(FakeWB.calls) == 1


def test_rollback_path_rechecks_current_limits(env):
    """Откат — новое решение «то, что было»: перед отправкой проверяются текущие минимум и потолок."""
    d = go(env, bid=400, new=250, min_bid=300)  # откат к 250, но минимум WB теперь 300
    assert d.status == "failed" and "ниже минимальной" in d.error and FakeWB.calls == []
    d = go(env, bid=400, new=550, max_cpm=500)  # потолок владельца снижен до 500
    assert d.status == "failed" and "потолка" in d.error and FakeWB.calls == []
    d = go(env, bid=400, new=350, min_bid=100)
    assert d.status == "applied" and FakeWB.calls == [(7, 1, "search", 350)]


def test_noop_not_sent(env):
    d = go(env, new=400)
    assert d.status == "rejected" and FakeWB.calls == []
