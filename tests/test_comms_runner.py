"""Ответы покупателям: повторно не шлём при сбое сети, отвеченное в кабинете WB убираем, вопросы и отзывы — по очереди."""
import asyncio
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app import comms_runner
from app.config import settings
from app.models import Base, Review, Seller


def run(coro):
    return asyncio.run(coro)


def iso(days_ago: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


class FakeComm:
    def __init__(self, feedbacks=(), questions=(), fail=None):
        self._f, self._q, self.fail, self.calls = list(feedbacks), list(questions), fail, []

    async def feedbacks(self, answered=False, take=100, skip=0):
        self.calls.append("feedbacks")
        return {"feedbacks": self._f}

    async def questions(self, answered=False, take=100, skip=0):
        self.calls.append("questions")
        return {"questions": self._q}

    async def answer_feedback(self, wb_id, text):
        self.calls.append(("answer", wb_id))
        if self.fail:
            raise self.fail


@pytest.fixture
def maker(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/t.db")
    m = async_sessionmaker(engine, expire_on_commit=False)

    async def init():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
    run(init())
    object.__setattr__(settings, "dry_run", False)
    comms_runner._turn.clear()
    yield m
    object.__setattr__(settings, "dry_run", True)
    run(engine.dispose())


def test_network_failure_is_not_resent(maker):
    async def go():
        async with maker() as s:
            seller = Seller(name="x", token_enc="x")
            s.add(seller)
            await s.flush()
            r = Review(seller_id=seller.id, wb_id="A", kind="review", rating=5, status="queued", draft="Спасибо за отзыв!")
            s.add(r)
            await s.commit()
            client = FakeComm(fail=httpx.ReadTimeout("timeout"))
            await comms_runner.send_queue(s, seller, client, limit=5)
            await comms_runner.send_queue(s, seller, client, limit=5)
            return r, client.calls
    r, calls = run(go())
    assert r.status == "error" and "Исход неизвестен" in r.note
    assert calls.count(("answer", "A")) == 1


def test_halted_queue_waits(maker):
    async def go():
        async with maker() as s:
            seller = Seller(name="x", token_enc="x", halted=True)
            s.add(seller)
            await s.flush()
            s.add(Review(seller_id=seller.id, wb_id="A", kind="review", rating=5, status="queued", draft="Спасибо!"))
            await s.commit()
            client = FakeComm()
            n = await comms_runner.send_queue(s, seller, client)
            return n, client.calls, (await s.scalars(select(Review))).one().status
    assert run(go()) == (0, [], "queued")


def test_answered_in_wb_leaves_work_and_kinds_alternate(maker):
    async def go():
        async with maker() as s:
            seller = Seller(name="x", token_enc="x", reviews_days=30)
            s.add(seller)
            await s.flush()
            s.add(Review(seller_id=seller.id, wb_id="OLD", kind="review", rating=5, status="draft", created=iso(2)))
            s.add(Review(seller_id=seller.id, wb_id="Q", kind="question", status="draft", created=iso(2)))
            await s.commit()
            client = FakeComm(feedbacks=[{"id": "NEW", "productValuation": 5, "text": "ok", "createdDate": iso(0.1)}])
            await comms_runner.sync_reviews(s, seller, client)   # отзывы
            await comms_runner.sync_reviews(s, seller, client)   # вопросы
            rows = {r.wb_id: r for r in (await s.scalars(select(Review))).all()}
            return rows, client.calls
    rows, calls = run(go())
    assert calls == ["feedbacks", "questions"]
    assert rows["OLD"].status == "skipped" and "кабинете WB" in rows["OLD"].note
    assert rows["Q"].status == "skipped"  # список вопросов пуст — значит, ответили
    assert rows["NEW"].status == "new"
