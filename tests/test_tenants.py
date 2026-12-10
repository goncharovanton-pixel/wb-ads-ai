"""Фокус-группа: приглашения и изоляция аккаунтов — участник не видит и не меняет чужое."""
import os
import subprocess
import sys
import textwrap

SCRIPT = textwrap.dedent(r'''
    import asyncio
    from fastapi.testclient import TestClient
    from app import db, wb_client, runner
    from app.models import Base, Review, Decision, Account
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
        async with db.Session() as s:
            s.add(Account(id=1, name="Владелец", kind="platform", max_cabinets=100))
            await s.commit()
    asyncio.run(init())
    c = TestClient(m.app)
    A = {"Authorization": "Bearer " + c.post("/api/login", json={"login": "admin", "password": "secret-admin-token"}).json()["token"]}
    own = c.post("/api/sellers", headers=A, json={"name": "Мой магазин", "token": "a" * 40}).json()["id"]
    async def objs():
        async with db.Session() as s:
            r = Review(seller_id=own, wb_id="X", kind="review", rating=5, status="draft", draft="Спасибо")
            d = Decision(seller_id=own, advert_id=1, nm_id=1, placement="combined", payment_type="cpm", old_bid=1, new_bid=2, reason="x")
            s.add_all([r, d]); await s.commit(); return r.id, d.id
    rid, did = asyncio.run(objs())

    # приглашение
    inv = c.post("/api/invites", headers=A, json={"note": "Ирина", "days": 7}).json()
    assert c.get("/api/join/" + inv["code"]).status_code == 200
    j = c.post("/api/join", json={"code": inv["code"], "company": "Посуда", "login": "irina", "password": "irina-pass-1"})
    assert j.status_code == 200, j.text
    T = {"Authorization": "Bearer " + j.json()["token"]}
    # одноразовое
    assert c.post("/api/join", json={"code": inv["code"], "company": "Ещё", "login": "other", "password": "other-pass-1"}).status_code == 404

    st = c.get("/api/state", headers=T).json()
    assert st["platform"] is False and st["tester"] is True and st["role"] == "owner"
    assert c.get("/api/sellers", headers=T).json() == []
    for path in (f"/api/sellers/{own}/overview", f"/api/sellers/{own}/products", f"/api/sellers/{own}/comms",
                 f"/api/sellers/{own}/actions", f"/api/sellers/{own}/token"):
        assert c.get(path, headers=T).status_code == 404, path
    assert c.patch(f"/api/sellers/{own}", headers=T, json={"autopilot": True}).status_code == 404
    assert c.post(f"/api/sellers/{own}/halt", headers=T, json={"on": True}).status_code == 404
    assert c.delete(f"/api/sellers/{own}", headers=T).status_code == 404
    assert c.put(f"/api/reviews/{rid}", headers=T, json={"draft": "взлом"}).status_code == 404
    assert c.post(f"/api/reviews/{rid}/skip", headers=T).status_code == 404
    assert c.post(f"/api/decisions/{did}/reject", headers=T).status_code == 404
    # чужой токен WB: имя кабинета не раскрываем
    r = c.post("/api/sellers", headers=T, json={"name": "Копия", "token": "a" * 40})
    assert r.status_code == 409 and "Мой магазин" not in r.text
    # свой кабинет — можно, и владелец его не видит в своём списке
    mine = c.post("/api/sellers", headers=T, json={"name": "Посуда WB", "token": "b" * 40}).json()["id"]
    assert [x["name"] for x in c.get("/api/sellers", headers=T).json()] == ["Посуда WB"]
    assert [x["name"] for x in c.get("/api/sellers", headers=A).json()] == ["Мой магазин"]
    assert c.get(f"/api/sellers/{mine}/overview", headers=A).status_code == 404  # и наоборот
    # подключения: у каждого свои; название подтянулось из WB
    assert [x["name"] for x in c.get("/api/connections", headers=T).json()] == ["Посуда WB"]
    cn = c.get("/api/connections", headers=A).json()[0]
    assert cn["legal_name"] == "Тест · ИП Тест" and cn["status"]["level"] in ("ok", "loading")
    assert c.post(f"/api/sellers/{own}/check", headers=T).status_code == 404
    # общий дашборд: у каждого — только свои магазины
    assert [x["name"] for x in c.get("/api/summary", headers=T).json()["shops"]] == ["Посуда WB"]
    assert [x["name"] for x in c.get("/api/summary?days=30", headers=A).json()["shops"]] == ["Мой магазин"]
    # лимит кабинетов
    for k in "cd":
        c.post("/api/sellers", headers=T, json={"name": k, "token": k * 40})
    assert c.post("/api/sellers", headers=T, json={"name": "e", "token": "e" * 40}).status_code == 409
    # платформенное — не участнику
    assert c.get("/api/invites", headers=T).status_code == 403
    assert c.get("/api/accounts", headers=T).status_code == 403
    assert c.put("/api/telegram", headers=T, json={"token": "x" * 30}).status_code == 403
    # журнал: свои действия видит, чужие — нет
    assert "Приглашение создано" not in str(c.get(f"/api/sellers/{mine}/actions", headers=T).json())
    # владелец видит участника и закрывает доступ: вход и токен перестают работать, кабинеты на стоп-кране
    accs = c.get("/api/accounts", headers=A).json()
    t = [a for a in accs if a["name"] == "Посуда"][0]
    assert t["users"] == ["irina"] and len(t["cabinets"]) == 3
    assert c.patch(f"/api/accounts/{t['id']}", headers=A, json={"active": False}).status_code == 200
    assert c.get("/api/state", headers=T).status_code == 401
    assert c.post("/api/login", json={"login": "irina", "password": "irina-pass-1"}).status_code == 403
    print("OK")
''')


def test_focus_group_isolation(tmp_path):
    from cryptography.fernet import Fernet
    env = {**os.environ, "DATABASE_URL": f"sqlite+aiosqlite:///{tmp_path}/t.db", "ADMIN_TOKEN": "secret-admin-token",
           "SECRET_KEY": Fernet.generate_key().decode(), "DRY_RUN": "true"}
    r = subprocess.run([sys.executable, "-c", SCRIPT], env=env, capture_output=True, text=True, timeout=120,
                       cwd=os.path.dirname(os.path.dirname(__file__)))
    assert r.returncode == 0 and "OK" in r.stdout, r.stderr[-3000:]
