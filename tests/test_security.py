"""Роли, сессии и защита входа: отдельный процесс со своей временной базой (как test_shops)."""
import os
import subprocess
import sys
import textwrap

SCRIPT = textwrap.dedent(r'''
    import asyncio
    from fastapi.testclient import TestClient
    from app import db, wb_client, runner
    from app.models import Base
    import app.main as m

    async def scopes(tok):
        return {k: True for k in wb_client.SCOPES}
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
    c = TestClient(m.app)
    login = lambda l, p: c.post("/api/login", json={"login": l, "password": p})
    A = {"Authorization": "Bearer " + login("admin", "secret-admin-token").json()["token"]}
    sid = c.post("/api/sellers", headers=A, json={"name": "Свечи", "token": "a" * 40}).json()["id"]
    assert c.post("/api/users", headers=A, json={"login": "anna", "role": "manager", "password": "manager-pass-1"}).status_code == 200
    M = {"Authorization": "Bearer " + login("anna", "manager-pass-1").json()["token"]}

    # менеджер: настройки товара без денег — можно; ИИ, бюджет, массовые ответы, ставки — нельзя
    assert c.put(f"/api/sellers/{sid}/products", headers=M, json={"nm_id": 1, "buyout_pct": 90}).status_code == 200
    assert c.put(f"/api/sellers/{sid}/products", headers=M, json={"nm_id": 1, "ai_enabled": True}).status_code == 403
    assert c.put(f"/api/sellers/{sid}/products", headers=M, json={"nm_id": 1, "daily_budget": 5000}).status_code == 403
    assert c.post(f"/api/sellers/{sid}/reviews/answer-positive", headers=M, json={"min_rating": 4}).status_code == 403
    assert c.post("/api/decisions/1/apply", headers=M).status_code == 403
    assert c.post(f"/api/sellers/{sid}/halt", headers=M, json={"on": True}).status_code == 403

    # руководитель: неполный запрос не выключает ИИ
    assert c.put(f"/api/sellers/{sid}/products", headers=A, json={"nm_id": 1, "ai_enabled": True, "daily_budget": 700}).status_code == 200
    r = c.put(f"/api/sellers/{sid}/products", headers=A, json={"nm_id": 1, "buyout_pct": 80}).json()
    assert r["ai_enabled"] is True and r["daily_budget"] == 700 and r["buyout_pct"] == 80

    # стоп-кран и журнал
    assert c.post(f"/api/sellers/{sid}/halt", headers=A, json={"on": True}).json()["halted"] is True
    acts = [a["action"] for a in c.get(f"/api/sellers/{sid}/actions", headers=A).json()]
    assert "Стоп-кран включён" in acts and "Товар 1: настройки" in acts and "Кабинет добавлен" in acts

    # «выйти везде»: старые токены больше не работают
    assert c.post("/api/logout-all", headers=A).status_code == 200
    assert c.get("/api/state", headers=A).status_code == 401
    assert c.get("/api/state", headers=M).status_code == 401
    assert login("anna", "manager-pass-1").status_code == 200

    # подбор пароля: после 5 неудач — 429, даже с верным паролем
    for _ in range(5):
        assert login("anna", "wrong-password").status_code == 401
    assert login("anna", "manager-pass-1").status_code == 429
    print("OK")
''')


def test_roles_sessions_and_login_throttle(tmp_path):
    from cryptography.fernet import Fernet
    env = {**os.environ, "DATABASE_URL": f"sqlite+aiosqlite:///{tmp_path}/t.db", "ADMIN_TOKEN": "secret-admin-token",
           "SECRET_KEY": Fernet.generate_key().decode(), "DRY_RUN": "true"}
    r = subprocess.run([sys.executable, "-c", SCRIPT], env=env, capture_output=True, text=True, timeout=120,
                       cwd=os.path.dirname(os.path.dirname(__file__)))
    assert r.returncode == 0 and "OK" in r.stdout, r.stderr[-3000:]


def test_log_redacts_bot_token():
    import logging
    from app.logs import Redact
    r = logging.LogRecord("httpx", logging.INFO, "", 0, 'HTTP Request: POST %s "200"', ("https://api.telegram.org/bot123456:AA-x_Y/getUpdates",), None)
    Redact().filter(r)
    assert "AA-x_Y" not in r.getMessage() and "/bot***/getUpdates" in r.getMessage()
