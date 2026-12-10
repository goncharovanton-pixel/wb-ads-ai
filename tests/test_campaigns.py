"""Создание кампании и состав товаров: что уходит в WB и защиты (роль, стоп-кран, бюджет, свой кабинет)."""
import os
import subprocess
import sys
import textwrap

SCRIPT = textwrap.dedent(r'''
    import asyncio
    from fastapi.testclient import TestClient
    from app import db, wb_client, runner
    from app.models import Base, Account, Item, BudgetTopup, ActionLog
    import app.main as m
    from sqlalchemy import select

    calls = []
    async def scopes(tok): return {k: True for k in wb_client.SCOPES}
    async def no_sync(sid): calls.append(("sync", sid))
    wb_client.check_scopes = scopes
    async def _no_info(tok): return {"name": "ИП Тест", "trade_mark": "Тест", "sid": "x"}
    wb_client.seller_info = _no_info
    runner.run_seller = no_sync
    m._resync_soon = lambda sid, delay=70: calls.append(("resync", sid))
    async def create(self, name, nms, bid_type, payment_type, placements):
        calls.append(("create", name, list(nms), bid_type, payment_type, list(placements))); return 777
    async def deposit(self, advert_id, rub, source):
        calls.append(("deposit", advert_id, rub, source)); return float(rub)
    async def start(self, advert_id): calls.append(("start", advert_id))
    async def nms(self, advert_id, add=(), delete=()):
        calls.append(("nms", advert_id, list(add), list(delete))); return {"added": list(add), "deleted": list(delete)}
    W = wb_client.WBClient
    W.create_campaign, W.deposit, W.start, W.campaign_products = create, deposit, start, nms

    async def init():
        async with db.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with db.Session() as s:
            s.add(Account(id=1, name="Владелец", kind="platform", max_cabinets=100)); await s.commit()
    asyncio.run(init())
    c = TestClient(m.app)
    A = {"Authorization": "Bearer " + c.post("/api/login", json={"login": "admin", "password": "secret-admin-token"}).json()["token"]}
    sid = c.post("/api/sellers", headers=A, json={"name": "Магазин", "token": "a" * 40}).json()["id"]
    body = {"name": "Свечи — поиск", "nm_ids": [11, 12], "bid_type": "manual", "payment_type": "cpc",
            "placements": ["search", "recommendations"], "budget": 1500, "source": 1, "start": True}

    assert c.post(f"/api/sellers/{sid}/campaigns", headers=A, json={**body, "budget": 500}).status_code == 422
    assert c.post(f"/api/sellers/{sid}/campaigns", headers=A, json={**body, "budget": 0}).status_code == 422  # старт без бюджета
    r = c.post(f"/api/sellers/{sid}/campaigns", headers=A, json=body)
    assert r.status_code == 200, r.text
    assert r.json()["advert_id"] == 777 and r.json()["started"] is True
    assert calls[-4:] == [("create", "Свечи — поиск", [11, 12], "manual", "cpc", ["search", "recommendations"]),
                          ("deposit", 777, 1500, 1), ("start", 777), ("resync", sid)], calls
    async def check():
        async with db.Session() as s:
            t = (await s.scalars(select(BudgetTopup))).all()
            assert [(x.advert_id, x.amount, x.status) for x in t] == [(777, 1500, "done")]
            acts = [a.action for a in (await s.scalars(select(ActionLog))).all()]
            assert "Кампания создана" in acts and "Кампания запущена" in acts
            s.add_all([Item(seller_id=sid, advert_id=777, nm_id=11, placement="search", status=9, bid=100),
                       Item(seller_id=sid, advert_id=777, nm_id=12, placement="search", status=9, bid=100)])
            await s.commit()
    asyncio.run(check())

    # состав: добавить новый, убрать один; последний убрать нельзя
    r = c.patch(f"/api/sellers/{sid}/campaigns/777/products", headers=A, json={"add": [13, 11], "delete": [12]})
    assert r.status_code == 200, r.text
    assert calls[-2] == ("nms", 777, [13], [12])
    assert c.patch(f"/api/sellers/{sid}/campaigns/777/products", headers=A, json={"delete": [11]}).status_code == 409
    assert c.patch(f"/api/sellers/{sid}/campaigns/999/products", headers=A, json={"add": [1]}).status_code == 404

    # менеджер — нельзя; стоп-кран — нельзя
    c.post("/api/users", headers=A, json={"login": "mgr", "password": "mgr-pass-123", "role": "manager", "name": "М"})
    M = {"Authorization": "Bearer " + c.post("/api/login", json={"login": "mgr", "password": "mgr-pass-123"}).json()["token"]}
    assert c.post(f"/api/sellers/{sid}/campaigns", headers=M, json=body).status_code == 403
    assert c.patch(f"/api/sellers/{sid}/campaigns/777/products", headers=M, json={"add": [5]}).status_code == 403
    c.post(f"/api/sellers/{sid}/halt", headers=A, json={"on": True})
    n = len(calls)
    assert c.post(f"/api/sellers/{sid}/campaigns", headers=A, json=body).status_code == 409
    assert c.patch(f"/api/sellers/{sid}/campaigns/777/products", headers=A, json={"add": [5]}).status_code == 409
    assert len(calls) == n  # в WB ничего не ушло
    print("OK")
''')


def test_campaign_create_and_products(tmp_path):
    from cryptography.fernet import Fernet
    env = {**os.environ, "DATABASE_URL": f"sqlite+aiosqlite:///{tmp_path}/t.db", "ADMIN_TOKEN": "secret-admin-token",
           "SECRET_KEY": Fernet.generate_key().decode(), "DRY_RUN": "false"}
    r = subprocess.run([sys.executable, "-c", SCRIPT], env=env, capture_output=True, text=True, timeout=120,
                       cwd=os.path.dirname(os.path.dirname(__file__)))
    assert r.returncode == 0 and "OK" in r.stdout, r.stderr[-3000:]
