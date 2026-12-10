"""Несколько кабинетов: проверка токена при добавлении, дубликат, переименование, удаление всех данных.
Отдельный процесс со своей временной базой — чтобы не трогать настройки остальных тестов."""
import os
import subprocess
import sys
import textwrap

SCRIPT = textwrap.dedent(r'''
    import asyncio
    from fastapi.testclient import TestClient
    from sqlalchemy import text
    from app import db, runner, wb_client
    from app.models import Base
    import app.main as m

    async def scopes(tok):
        return {k: not tok.startswith("bad") for k in wb_client.SCOPES}

    async def no_sync(sid):
        return None
    wb_client.check_scopes = scopes
    async def _no_info(tok): return {"name": "ИП Тест", "trade_mark": "Тест", "sid": "x"}
    wb_client.seller_info = _no_info
    runner.run_seller = no_sync

    async def init():
        async with db.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
    asyncio.run(init())
    c = TestClient(m.app)  # без with: фоновые циклы не запускаются
    H = {"Authorization": "Bearer " + c.post("/api/login", json={"login": "admin", "password": "secret-admin-token"}).json()["token"]}
    a = c.post("/api/sellers", headers=H, json={"name": "Свечи", "token": "a" * 40})
    assert a.status_code == 200, a.text
    assert c.post("/api/sellers", headers=H, json={"name": "Снова", "token": "a" * 40}).status_code == 409
    assert c.post("/api/sellers", headers=H, json={"name": "Плохой", "token": "bad" + "x" * 40}).status_code == 422
    b = c.post("/api/sellers", headers=H, json={"name": "Коробки", "token": "b" * 40}).json()
    assert c.patch(f"/api/sellers/{b['id']}", headers=H, json={"name": "Коробки опт"}).json()["name"] == "Коробки опт"
    r = c.put(f"/api/sellers/{b['id']}/taxes", headers=H, json={"valid_from": "2026-01-01", "mode": "usn6", "rate": 6})
    assert r.status_code == 200, r.text
    assert c.delete(f"/api/sellers/{b['id']}", headers=H).json()["ok"]
    assert [x["name"] for x in c.get("/api/sellers", headers=H).json()] == ["Свечи"]
    async def left():
        async with db.Session() as s:
            return (await s.execute(text("select count(*) from tax_rates"))).scalar()
    assert asyncio.run(left()) == 0
    print("OK")
''')


def test_add_rename_delete_shop(tmp_path):
    from cryptography.fernet import Fernet
    env = {**os.environ, "DATABASE_URL": f"sqlite+aiosqlite:///{tmp_path}/t.db", "ADMIN_TOKEN": "secret-admin-token",
           "SECRET_KEY": Fernet.generate_key().decode(), "DRY_RUN": "true"}
    r = subprocess.run([sys.executable, "-c", SCRIPT], env=env, capture_output=True, text=True, timeout=120,
                       cwd=os.path.dirname(os.path.dirname(__file__)))
    assert r.returncode == 0 and "OK" in r.stdout, r.stderr[-2000:]
