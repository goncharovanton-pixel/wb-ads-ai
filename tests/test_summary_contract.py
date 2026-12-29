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
    assert data["account_id"] == "1" and isinstance(data["account_id"], str)
    assert empty["account_id"] == "1"  # и при пустых данных

    # --- два аккаунта: у каждого свой account_id и свои id магазинов (id магазина != id аккаунта) ---
    from datetime import datetime, timedelta, timezone
    from app.models import Seller
    inv = c.post("/api/invites", headers=A, json={"note": "Второй", "days": 7}).json()
    j = c.post("/api/join", json={"code": inv["code"], "company": "Вторая", "login": "second", "password": "second-pass-1"})
    assert j.status_code == 200, j.text
    T = {"Authorization": "Bearer " + j.json()["token"]}
    # у второго аккаунта пока нет магазинов: пусто, но account_id есть и он не равен первому
    e2 = c.get("/api/summary", headers=T).json()
    assert e2["shops"] == [] and e2["account_id"] not in ("", "1") and e2["account_id"].isdigit()
    s2 = c.post("/api/sellers", headers=T, json={"name": "Свежий", "token": "b" * 40}).json()["id"]
    s3 = c.post("/api/sellers", headers=T, json={"name": "Устаревший", "token": "c" * 40}).json()["id"]
    s4 = c.post("/api/sellers", headers=T, json={"name": "Недоступный", "token": "d" * 40}).json()["id"]
    assert len({sid, s2, s3, s4}) == 4
    now = datetime.now(timezone.utc)

    async def mark():
        async with db.Session() as s:
            for i, (ts, err) in {sid: (now - timedelta(minutes=2), None), s2: (now - timedelta(minutes=2), None),
                                 s3: (now - timedelta(days=3), "WB 401"), s4: (now - timedelta(hours=1), "WB 429")}.items():
                x = await s.get(Seller, i); x.last_sync, x.last_error = ts, err
            await s.commit()
    asyncio.run(mark())

    def fake_view(spend, cov):
        return {"totals": {"orders_sum": 1000.0, "orders_qty": 10, "ad_spend": spend, "profit": 50.0, "drr": 12.3},
                "prev_totals": {"orders_sum": 900.0, "orders_qty": 9, "ad_spend": spend, "profit": 40.0},
                "delta": {}, "finance": {}, "current": [], "profit_coverage_pct": cov}
    async def view(seller_id, days, user, session):
        if seller_id == s4:
            raise RuntimeError("WB недоступен")
        return fake_view(123.45, 80) if seller_id in (sid, s2) else fake_view(0.0, 0)
    m.dashboard_view = view

    d1 = c.get("/api/summary", headers=A).json()
    d2 = c.get("/api/summary", headers=T).json()
    assert d1["account_id"] == "1" and d2["account_id"] == e2["account_id"] != d1["account_id"]
    assert [x["id"] for x in d1["shops"]] == [sid] and [x["id"] for x in d2["shops"]] == [s2, s3, s4]
    fresh, stale, down = d2["shops"]
    # свежий: расход в рублях, покрытие себестоимости в процентах 0..100
    assert fresh["totals"]["ad_spend"] == 123.45 and fresh["profit_coverage_pct"] == 80
    assert fresh["last_sync"] is not None and fresh["last_error"] is None and "error" not in fresh
    # устаревший: last_sync и last_error сохранены как есть, вычислять «свежесть» — задача потребителя
    assert stale["last_sync"] < fresh["last_sync"] and stale["last_error"] == "WB 401"
    # частично недоступный: остальные магазины на месте, у этого — error, а last_sync/last_error не потеряны
    assert down["error"] and down["last_sync"] is not None and down["last_error"] == "WB 429" and "totals" not in down
    assert d2["totals"]["ad_spend"] == 123.45
    print("OK")
''')


def test_summary_contract(tmp_path):
    from cryptography.fernet import Fernet
    env = {**os.environ, "DATABASE_URL": f"sqlite+aiosqlite:///{tmp_path}/t.db", "ADMIN_TOKEN": "secret-admin-token",
           "SECRET_KEY": Fernet.generate_key().decode(), "DRY_RUN": "true"}
    r = subprocess.run([sys.executable, "-c", SCRIPT], env=env, capture_output=True, text=True, timeout=120,
                       cwd=os.path.dirname(os.path.dirname(__file__)))
    assert r.returncode == 0 and "OK" in r.stdout, r.stderr[-3000:]
