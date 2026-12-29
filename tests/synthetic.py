"""Вымышленные магазины для тестов «Сравнить товары» и «Этикеток». Сеть закрыта, фоновые циклы не запускаются."""
import json
import os
import sys
from datetime import timedelta


def block_network():
    """Любой выход наружу в тесте — ошибка: и WB, и Ozon, и ИИ ходят через httpx.AsyncClient."""
    import httpx

    async def no(*a, **k):
        raise httpx.ConnectError("синтетический стенд: сети нет")
    httpx.AsyncClient.send = no


async def seed():
    from app import db, runner
    from app.auth import hash_password
    from app.crypto import encrypt
    from app.models import Account, Base, Item, Product, SaleDay, Seller, User, now
    today = runner.msk_now().date()
    async with db.engine.begin() as c:
        await c.run_sync(Base.metadata.create_all)
    async with db.Session() as s:
        s.add_all([Account(id=1, name="Синтетика", kind="platform", max_cabinets=100), Account(id=2, name="Второй клиент", kind="tester")])
        for login, role, acc in (("owner", "owner", 1), ("manager", "manager", 1), ("second", "owner", 2)):
            s.add(User(login=login, name="", role=role, account_id=acc, password_hash=hash_password(login + "-pass-1")))
        kw = dict(checked_at=now(), last_sync=now())
        s.add_all([Seller(id=1, account_id=1, name="Свечи и дом", token_enc=encrypt("w" * 40), **kw),
                   Seller(id=2, account_id=1, name="Свечи и дом", platform="ozon", ext_id="1000001", token_enc=encrypt("o" * 40), **kw),
                   Seller(id=3, account_id=2, name="Чужой магазин", token_enc=encrypt("x" * 40), **kw)])
        await s.flush()
        for sid, nm, art in ((1, 101, "СВЕЧА-АМБРА"), (1, 102, "СВЕЧА-ХЛОПОК"), (2, 201, "OZ-АМБРА"), (3, 901, "ЧУЖОЙ-ТОВАР")):
            s.add(Product(seller_id=sid, nm_id=nm, vendor_code=art, title="Товар для синтетической проверки", buyout_pct=85, ai_enabled=False))
            s.add(SaleDay(seller_id=sid, nm_id=nm, day=(today - timedelta(days=1)).isoformat(), article=art, orders_qty=3, orders_sum=2400,
                          sales_qty=2, sales_sum=1600, returns_qty=0, cancels=0, buyer_sum=2000, fbs_qty=0, subject="Свечи"))
        s.add(Item(seller_id=1, advert_id=501, name="Амбра", status=9, bid_type="unified", nm_id=101, placement="combined", bid=260, min_bid=150,
                   views=1000, clicks=40, orders=9, spend=1800, revenue=9000, spend_today=120))
        await s.commit()


def serve(port: int):
    import asyncio

    import uvicorn
    block_network()
    asyncio.run(seed())
    from app import db
    asyncio.run(db.engine.dispose())
    import app.main as m
    uvicorn.run(m.app, host="127.0.0.1", port=port, lifespan="off", log_level="warning")


if __name__ == "__main__":
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    serve(int(sys.argv[1]))
