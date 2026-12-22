"""Контракт /api/summary для внешних потребителей: ключи, привязка к аккаунту, отсутствие синхронизации.

Только синтетические данные и заглушки WB; сеть не используется.
"""
import os
import subprocess
import sys
import textwrap

SCRIPT = textwrap.dedent(r'''
    import asyncio
    from fastapi.testclient import TestClient
    from app import db, wb_client, runner
    from app.models import Base, Account
    import app.main as m

    async def scopes(tok):
        return {k: True for k in wb_client.SCOPES}
    async def _no_info(tok): return {"name": "ИП Тест", "trade_mark": "Тест", "sid": "x"}
    async def no_sync(sid): return None
    wb_client.check_scopes, wb_client.seller_info, runner.run_seller = scopes, _no_info, no_sync

    async def init():
        async with db.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with db.Session() as s:
            s.add(Account(id=1, name="Владелец", kind="platform", max_cabinets=100))
            await s.commit()
    asyncio.run(init())
    c = TestClient(m.app)
    A = {"Authorization": "Bearer " + c.post("/api/login", json={"login": "admin", "password": "secret-admin-token"}).json()["token"]}

    # нет магазинов: пустой список, а не нули и не ошибка
    empty = c.get("/api/summary", headers=A).json()
    assert empty["shops"] == [] and empty["days"] == 7

    sid = c.post("/api/sellers", headers=A, json={"name": "Магазин", "token": "a" * 40}).json()["id"]
    data = c.get("/api/summary?days=14", headers=A).json()
    assert data["days"] == 14 and set(data) >= {"totals", "delta", "shops", "daily"}
    shop = data["shops"][0]
    assert shop["id"] == sid
    # свежесть и ошибки — отдельные поля; «синхронизации не было» = None, а не 0 и не пустая строка
    for key in ("last_sync", "last_error", "currency", "halted"):
        assert key in shop, key
    assert shop["last_sync"] is None
    # без входа — отказ
    assert c.get("/api/summary").status_code == 401
    print("OK")
''')


def test_summary_contract(tmp_path):
    from cryptography.fernet import Fernet
    env = {**os.environ, "DATABASE_URL": f"sqlite+aiosqlite:///{tmp_path}/t.db", "ADMIN_TOKEN": "secret-admin-token",
           "SECRET_KEY": Fernet.generate_key().decode(), "DRY_RUN": "true"}
    r = subprocess.run([sys.executable, "-c", SCRIPT], env=env, capture_output=True, text=True, timeout=120,
                       cwd=os.path.dirname(os.path.dirname(__file__)))
    assert r.returncode == 0 and "OK" in r.stdout, r.stderr[-3000:]
