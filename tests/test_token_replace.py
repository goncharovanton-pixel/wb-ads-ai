"""Замена токена WB: новый токен обязан быть того же магазина (sid). Отдельный процесс со своей временной базой,
всё синтетическое — в WB и другие сервисы тест не ходит."""
import os
import subprocess
import sys
import textwrap

SCRIPT = textwrap.dedent(r'''
    import asyncio, base64, json
    from fastapi.testclient import TestClient
    from sqlalchemy import create_engine, inspect, text
    from app import db, runner, wb_client
    from app.auth import hash_password
    from app.crypto import decrypt, encrypt
    from app.models import Account, ActionLog, Base, Product, Seller, User
    import app.main as m

    def jwt(sid, mark):
        part = base64.urlsafe_b64encode(json.dumps({"sid": sid, "mark": mark}).encode()).decode().rstrip("=")
        return f"head.{part}.sign-{mark}"

    SID_A, SID_B = "aaaaaaaa-0000-4000-8000-000000000001", "bbbbbbbb-0000-4000-8000-000000000002"
    INFO, asked, synced = {}, [], []  # ответы «WB»: токен -> seller-info; нет токена — WB не ответил

    async def scopes(tok):
        return {k: not tok.startswith("bad") for k in wb_client.SCOPES}

    async def info(tok):
        asked.append(tok)
        return INFO.get(tok)

    async def no_sync(sid):
        synced.append(sid)
    wb_client.check_scopes, wb_client.seller_info, runner.run_seller = scopes, info, no_sync

    A1, A2, B = jwt(SID_A, "a1"), jwt(SID_A, "a2"), jwt(SID_B, "b")
    INFO[A2] = {"name": "ИП Альфа Новое Имя", "trade_mark": "Альфа+", "sid": SID_A.upper()}
    INFO[B] = {"name": "ИП Бета", "trade_mark": "Бета", "sid": SID_B}

    async def seed():
        async with db.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with db.Session() as s:
            s.add_all([Account(id=1, name="Первый", kind="platform"), Account(id=2, name="Второй", kind="tester")])
            for login, role, acc in (("owner", "owner", 1), ("manager", "manager", 1), ("second", "owner", 2)):
                s.add(User(login=login, password_hash=hash_password("secret-pass-1"), role=role, account_id=acc))
            await s.commit()
    asyncio.run(seed())

    async def put(sid, token, wb_sid=None, err="старая ошибка"):
        """Запись кабинета как в базе до замены: без wb_sid — старая запись."""
        async with db.Session() as s:
            old = await s.get(Seller, sid)
            if old:
                await s.delete(old)
                await s.commit()
            s.add(Seller(id=sid, account_id=1, name="Свечи", token_enc=encrypt(token) if token else "мусор",
                         legal_name="Альфа · ИП Альфа", scopes="{}", last_error=err, **({"wb_sid": wb_sid} if wb_sid else {})))
            await s.commit()

    async def add_history():
        async with db.Session() as s:
            s.add(Product(seller_id=17, nm_id=101, cost_price=50))
            await s.commit()

    async def state(sid=17):
        async with db.Session() as s:
            x = await s.get(Seller, sid)
            rows = (await s.execute(text("select nm_id, cost_price from products where seller_id = 17"))).all()
            log = (await s.execute(text("select count(*) from action_log"))).scalar()
            try:
                tok = decrypt(x.token_enc)
            except Exception:
                tok = None
            return (tok, getattr(x, "wb_sid", None), x.name, x.legal_name, x.scopes, x.last_error, str(x.checked_at), list(map(tuple, rows)), log)

    c = TestClient(m.app)  # без with: фоновые циклы не запускаются
    def auth(login):
        return {"Authorization": "Bearer " + c.post("/api/login", json={"login": login, "password": "secret-pass-1"}).json()["token"]}
    H = auth("owner")

    def refused(token, code, headers=H):
        before = asyncio.run(state())
        r = c.put("/api/sellers/17/token", headers=headers, json={"token": token})
        assert r.status_code == code, (r.status_code, r.text)
        assert asyncio.run(state()) == before, "отказ не должен ничего менять"
        assert not synced and token not in r.text and SID_A not in r.text and SID_B not in r.text
        return r.json()["detail"]

    # старая запись без сохранённого sid, старый токен отозван (WB по нему не отвечает): sid берём из самого токена
    asyncio.run(put(17, A1))
    asyncio.run(add_history())
    assert "другого магазина" in refused(B, 409)
    asked.clear()
    # чужой владелец и менеджер не доходят до WB
    refused(A2, 404, auth("second"))
    refused(A2, 403, auth("manager"))
    assert not asked
    # WB не ответил или не вернул sid — принадлежность не доказана, даже если sid в новом токене совпадает
    a3 = jwt(SID_A, "a3")
    assert "не подтвердил" in refused(a3, 503)
    INFO[a3] = {"name": "ИП Альфа", "trade_mark": None, "sid": None}
    refused(a3, 503)
    # без обязательных прав — прежний отказ
    refused("bad" + "x" * 40, 422)

    # тот же магазин: новый ключ и новое название проходят, sid запоминается, история на месте
    asked.clear()
    r = c.put("/api/sellers/17/token", headers=H, json={"token": A2})
    assert r.status_code == 200, r.text
    after = asyncio.run(state())
    assert after[0] == A2 and after[1] == SID_A and after[3] == "Альфа+ · ИП Альфа Новое Имя" and after[5] is None, after
    assert after[7] == [(101, 50.0)] and after[2] == "Свечи"
    assert asked == [A2], asked  # seller-info — под жёстким лимитом, спрашиваем один раз
    assert "wb_sid" not in c.get("/api/connections", headers=H).text

    # сохранённый sid важнее всего остального: чужой токен отклонён
    refused(B, 409)

    # старая запись с токеном без sid внутри: спрашиваем WB по старому токену
    plain = "p" * 40
    asyncio.run(put(17, plain))
    INFO[plain] = {"name": "ИП Альфа", "trade_mark": None, "sid": SID_A}
    refused(B, 409)
    assert c.put("/api/sellers/17/token", headers=H, json={"token": A2}).status_code == 200

    # доказать нечем (старый токен без sid и не работает, либо не расшифровывается) — честный отказ и безопасный путь
    del INFO[plain]
    for old in (plain, None):
        asyncio.run(put(17, old))
        assert "новый кабинет" in refused(A2, 409)

    # проверка подключения дописывает sid старой записи по её же токену, но никогда не переписывает
    asyncio.run(put(17, A2))
    assert c.post("/api/sellers/17/check", headers=H).status_code == 200
    assert asyncio.run(state())[1] == SID_A
    asyncio.run(put(17, B, wb_sid=SID_A))
    assert c.post("/api/sellers/17/check", headers=H).status_code == 200
    assert asyncio.run(state())[1] == SID_A

    # новый кабинет сразу получает sid
    b2 = jwt(SID_B, "b2")
    INFO[b2] = INFO[B]
    added = c.post("/api/sellers", headers=H, json={"name": "Новый", "token": b2})
    assert added.status_code == 200, added.text
    assert asyncio.run(state(added.json()["id"]))[1] == SID_B

    # миграция старой базы: колонка добавляется, повторный запуск безопасен
    eng = create_engine("sqlite://")
    with eng.begin() as conn:
        Base.metadata.create_all(conn)
        conn.execute(text("alter table sellers drop column wb_sid"))
        m._ensure_columns(conn)
        m._ensure_columns(conn)
        assert "wb_sid" in {col["name"] for col in inspect(conn).get_columns("sellers")}
    print("OK")
''')


def test_token_replace_requires_same_shop(tmp_path):
    from cryptography.fernet import Fernet
    env = {**os.environ, "DATABASE_URL": f"sqlite+aiosqlite:///{tmp_path}/t.db", "ADMIN_TOKEN": "secret-admin-token",
           "SECRET_KEY": Fernet.generate_key().decode(), "DRY_RUN": "true"}
    r = subprocess.run([sys.executable, "-c", SCRIPT], env=env, capture_output=True, text=True, timeout=120,
                       cwd=os.path.dirname(os.path.dirname(__file__)))
    assert r.returncode == 0 and "OK" in r.stdout, r.stderr[-2000:]
