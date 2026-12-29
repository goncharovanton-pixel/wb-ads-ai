"""Кабинет Ozon: подключение с проверкой ключей, ключи не уходят в ответы, WB-циклы его не трогают."""
import os
import subprocess
import sys
import textwrap

SCRIPT = textwrap.dedent(r'''
    import asyncio
    from fastapi.testclient import TestClient
    from app import db, ozon_client, runner, ozon_runner
    from app.models import Base, Account, Seller
    import app.main as m

    async def ok(self): return {"products": 3}
    async def perf_ok(self): return {"campaigns": 2}
    async def info(self): return {"name": "ООО Озон-Тест"}
    async def no_net(self, path, body=None, method="POST"): raise ozon_client.OzonNetworkError(path + ": Ozon не ответил (заглушка)")
    ozon_client.SellerAPI.call = no_net  # первая загрузка уходит в фон: в сеть она идти не должна
    ozon_client.SellerAPI.check, ozon_client.PerfAPI.check, ozon_client.SellerAPI.info = ok, perf_ok, info
    async def init():
        async with db.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with db.Session() as s:
            s.add(Account(id=1, name="Владелец", kind="platform", max_cabinets=100)); await s.commit()
    asyncio.run(init())
    c = TestClient(m.app)
    A = {"Authorization": "Bearer " + c.post("/api/login", json={"login": "admin", "password": "secret-admin-token"}).json()["token"]}
    body = {"name": "Озон", "client_id": "123456", "api_key": "k" * 36, "perf_client_id": "p-id", "perf_secret": "s" * 30}
    r = c.post("/api/sellers/ozon", headers=A, json=body)
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["platform"] == "ozon" and j["check"]["performance"] == {"campaigns": 2}
    assert "token_enc" not in j and "perf_enc" not in j and "k" * 36 not in r.text
    lst = c.get("/api/sellers", headers=A).text
    assert "token_enc" not in lst and "perf_enc" not in lst
    assert j["legal_name"] == "ООО Озон-Тест" and j["connection"]["status"]["level"] == "loading"
    conn = c.get("/api/connections", headers=A).json()
    assert conn[0]["scopes"] == {"seller": True, "performance": True} and "token_enc" not in str(conn)
    assert c.post("/api/sellers/ozon", headers=A, json=body).status_code == 409  # тот же Client-Id
    # ключ не принят — кабинет не добавляется
    async def bad(self): raise ozon_client.OzonError("401")
    ozon_client.SellerAPI.check = bad
    assert c.post("/api/sellers/ozon", headers=A, json={**body, "client_id": "777"}).status_code == 422
    # плановый цикл: Ozon идёт в ozon_runner, а не в WB
    seen = []
    async def oz_run(session, seller): seen.append(seller.platform)
    ozon_runner.run_seller = oz_run
    asyncio.run(runner.run_seller(j["id"]))
    assert seen == ["ozon"]
    print("OK")
''')


def test_ozon_cabinet(tmp_path):
    from cryptography.fernet import Fernet
    env = {**os.environ, "DATABASE_URL": f"sqlite+aiosqlite:///{tmp_path}/t.db", "ADMIN_TOKEN": "secret-admin-token",
           "SECRET_KEY": Fernet.generate_key().decode(), "DRY_RUN": "true"}
    r = subprocess.run([sys.executable, "-c", SCRIPT], env=env, capture_output=True, text=True, timeout=120,
                       cwd=os.path.dirname(os.path.dirname(__file__)))
    assert r.returncode == 0 and "OK" in r.stdout, r.stderr[-3000:]
