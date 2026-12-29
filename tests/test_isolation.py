"""Изоляция двух владельцев, двух площадок и ролей: ключи, номера кабинетов, выводы ИИ, фоновые задачи,
отчёты. Синтетика и заглушки, реальной сети и ИИ нет."""
from test_home import scenario


def test_ozon_key_never_goes_to_wildberries(tmp_path):
    scenario(tmp_path, r'''
        import httpx, re
        from app import comms_runner, llm, news_runner
        from app.config import settings
        SENT = []
        async def send(self, req, **kw):
            SENT.append(str(req.url) + " " + str(dict(req.headers)))
            return httpx.Response(401, json={}, request=req)
        httpx.AsyncClient.send = send
        async def ai(*a, **k): return "{}"
        llm.chat = ai
        object.__setattr__(settings, "llm_api_key", "stub")
        body = {"nm_id": 201, "items": [{"nm": 5, "text": "свеча 500 ₽"}], "url": "", "min_rating": 4}
        bad, seen = [], 0
        def walk(routes):
            for r in routes:
                sub = getattr(r, "routes", None) or getattr(getattr(r, "original_router", None), "routes", None)
                if sub: yield from walk(sub)
                elif hasattr(r, "methods"): yield r
        for r in walk(m.app.routes):
            if "{seller_id}" not in r.path or r.methods != {"POST"}: continue
            seen += 1
            url = re.sub(r"\{[a-z_]+\}", "1", r.path.replace("{seller_id}", "2"))
            c.post(url, headers=O, json=body)
            if any("wildberries" in u for u in SENT): bad.append(r.path); SENT.clear()
        assert seen > 10 and not bad, (seen, bad)
    ''')


def test_deleted_shop_number_is_not_given_to_another_account(tmp_path):
    scenario(tmp_path, r'''
        assert c.delete("/api/sellers/3", headers=S2).status_code == 200
        async def add(s):
            x = Seller(account_id=3, name="Новый", token_enc=encrypt("y" * 40)); s.add(x); await s.flush(); return x.id
        first = do(add)
        assert first == 4, first
        assert c.delete(f"/api/sellers/{first}", headers=E).status_code == 200
        assert do(add) == 5
    ''')


def test_manager_does_not_get_owner_conclusions(tmp_path):
    scenario(tmp_path, r'''
        from app.config import settings
        from app import llm
        async def put(s):
            log = AiLog(seller_id=1, kind="chat", user="owner", question="Прибыль?", answer="маржа 31 %")
            s.add(log); await s.flush()
            s.add(MemoryNote(seller_id=1, kind="lesson", source="ai", log_id=log.id, text="СЕКРЕТ-УРОК маржа 31 %"))
            s.add(MemoryNote(seller_id=1, kind="lesson", source="owner", text="ОБЩИЙ-УРОК фото важнее цены"))
            s.add(AiLog(seller_id=1, kind="factors", question="q", answer="СЕКРЕТ-ВЫВОД прибыль 100"))
        do(put)
        t = json.dumps(get("/api/sellers/1/factors", M), ensure_ascii=False)
        assert "СЕКРЕТ" not in t and "ОБЩИЙ-УРОК" in t, t[:300]
        assert "СЕКРЕТ-УРОК" in json.dumps(get("/api/sellers/1/factors", O), ensure_ascii=False)
        # перенос памяти не открывает менеджеру записи из разговоров
        f = c.get("/api/sellers/1/memory/export", headers=O).content
        assert c.post("/api/sellers/2/memory/import", headers=O, files={"file": ("m.json", f)}).status_code == 200
        t = json.dumps(get("/api/sellers/2/memory", M), ensure_ascii=False)
        assert "СЕКРЕТ" not in t and "ОБЩИЙ-УРОК" in t, t[:300]
        # совет по ДРР записан на того, кто спросил: менеджер с логином owner чужого не получит
        async def ai(*a, **k): return "СЕКРЕТ-ДРР"
        llm.chat = ai
        assert c.post("/api/sellers/1/drr-advice", headers=O).status_code == 200
        async def who(s): return await s.scalar(select(AiLog.user).where(AiLog.kind == "drr"))
        assert do(who) == "owner"
    ''')


def test_reused_login_does_not_inherit_history(tmp_path):
    scenario(tmp_path, r'''
        def user(role): return c.post("/api/users", headers=O, json={"login": "petr", "password": "petr-pass-1", "name": "", "role": role})
        assert user("owner").status_code == 200
        async def talk(s): s.add(AiLog(seller_id=1, kind="chat", user="petr", question="Прибыль?", answer="СЕКРЕТ"))
        do(talk)
        uid = next(u["id"] for u in get("/api/users") if u["login"] == "petr")
        assert c.delete(f"/api/users/{uid}", headers=O).status_code == 200
        assert user("manager").status_code == 200
        P = login("petr")
        assert get("/api/sellers/1/manager/history", P) == [] and "СЕКРЕТ" not in json.dumps(get("/api/sellers/1/memory", P))
    ''')


def test_drr_advice_is_logged_for_the_asking_user(tmp_path):
    scenario(tmp_path, r'''
        from app import llm
        async def ai(*a, **k): return "совет"
        llm.chat = ai
        assert c.post("/api/sellers/3/drr-advice", headers=S2).status_code == 200
        async def who(s): return await s.scalar(select(AiLog.user).where(AiLog.kind == "drr"))
        assert do(who) == "second"
    ''')


def test_chat_does_not_hold_the_database_while_waiting_for_ai(tmp_path):
    scenario(tmp_path, r'''
        from app import llm
        import sqlite3, os
        path = os.environ["DATABASE_URL"].split(":///")[1]
        free = []
        async def ai(*a, **k):
            db_ = sqlite3.connect(path, timeout=0.5)
            try: db_.execute("BEGIN IMMEDIATE"); db_.rollback(); free.append(True)
            except sqlite3.OperationalError: free.append(False)
            finally: db_.close()
            return "ответ"
        llm.chat = ai
        r = c.post("/api/sellers/2/manager", headers=O, json={"messages": [{"role": "user", "content": "как дела"}]})
        assert r.status_code == 200 and free and free[0] is True, (r.text[:300], free)
    ''')


def test_closed_account_is_not_served(tmp_path):
    scenario(tmp_path, r'''
        from app import notify, reports, comms_runner, news_runner
        from app.config import settings
        SENT, RAN = [], []
        async def send(text, **k): SENT.append((k.get("account_id"), text))
        async def token(s): return "t"
        notify.send, notify.bot_token = send, token
        async def nofile(*a, **k): pass
        notify.send_file = nofile
        reports.backup.run = lambda: None
        reports.REPORT_HOUR = 0
        assert c.patch("/api/accounts/2", headers=O, json={"active": False}).status_code == 200
        async def go():
            await reports.daily()
            async with db.Session() as s:
                return await reports.status_text(s, 2)
        status = asyncio.run(go())
        assert [a for a, _ in SENT] == [1], SENT
        assert "Свечи" not in status
        async def brief(sid, user): RAN.append(sid)
        m._make_brief = brief
        async def sync(session, seller, *a, **k): RAN.append(seller.id); return {}
        runner.sync_seller = news_runner.sync_seller = sync
        comms_runner.run = sync
        async def no(*a, **k): return 0
        news_runner.run_seller = no if not hasattr(news_runner, "run_seller") else news_runner.run_seller
        object.__setattr__(settings, "llm_api_key", "stub")
        real = runner.msk_now
        runner.msk_now = lambda: real().replace(hour=12)
        async def loops():
            await m._daily_briefs()
            await comms_runner.run_all()
            await news_runner.run_all()
        asyncio.run(loops())
        assert RAN and 3 not in RAN, RAN
    ''')


def test_report_does_not_call_missing_data_zero(tmp_path):
    scenario(tmp_path, r'''
        from app import reports
        async def hole(s):
            await s.execute(delete(DataDay).where(DataDay.seller_id == 1))
            await s.execute(delete(SaleDay).where(SaleDay.seller_id == 1))
            await s.execute(delete(AdDay).where(AdDay.seller_id == 1))
        async def text(s): return await reports.seller_day(s, await s.get(Seller, 1), day(0))
        do(hole)
        t = do(text)
        assert "Заказы: данные за этот день не загружены" in t and "Реклама: данные за этот день не загружены" in t, t
    ''')


def test_supply_reason_has_no_money_for_manager(tmp_path):
    scenario(tmp_path, r'''
        async def old(s):
            s.add(SupplyRequest(seller_id=1, okrug="Центральный", status="proposed", items=json.dumps(
                [{"nm_id": 101, "qty": 5, "why": "продаётся 2 шт. в день; склад WB выгоднее своего на 4321 ₽ в месяц"}]), alternatives="[]"))
        do(old)
        t = json.dumps(get("/api/sellers/1/supply-requests", M), ensure_ascii=False)
        assert "4321" not in t and "склад WB выгоднее своего" in t
        assert "4321" in json.dumps(get("/api/sellers/1/supply-requests"), ensure_ascii=False)
    ''')
