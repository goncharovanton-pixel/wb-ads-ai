"""Реклама Ozon: принадлежность аккаунта Performance магазину не доказуема — не показываем её подтверждённой,
не смешиваем магазины и ничего не запускаем. Заглушки вместо Ozon, реальной сети нет."""
from test_home import scenario

# httpx подменён: выдаётся токен только на верную пару, все обращения записываются
FAKE = r'''
    import httpx
    from app import ozon_runner
    CALLS, KEYS, MODE = [], {"acc-a": "secret-a", "acc-b": "secret-b"}, {"token": 200}
    class Fake:
        def __init__(self, *a, **k): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def post(self, url, json=None):
            CALLS.append(("POST", url))
            if MODE["token"] != 200: return httpx.Response(200 if MODE["token"] == "html" else MODE["token"], text="<html>")
            if KEYS.get(json["client_id"]) != json["client_secret"]: return httpx.Response(401, json={})
            return httpx.Response(200, json={"access_token": "t-" + json["client_id"], "expires_in": 1800})
    ozon_client.httpx.AsyncClient = Fake
    async def call(self, path, body=None, method="GET", params=None):   # block_network закрыл настоящий call
        await self._token()
        CALLS.append((method, "https://api-performance.ozon.ru" + path))
        return {"list": [{"id": "1"}]}
    ozon_client.PerfAPI.call = call
    async def ok(self): return {"products": 1}
    async def none(self): return None
    ozon_client.SellerAPI.check, ozon_client.SellerAPI.info = ok, none
    async def later(sid): pass
    runner.run_seller = later
    def put(cid, secret, sid=2, h=O):
        return c.put(f"/api/sellers/{sid}/performance", headers=h, json={"client_id": cid, "client_secret": secret})
    def add(client_id, cid, secret, h=E):
        return c.post("/api/sellers/ozon", headers=h, json={"client_id": client_id, "api_key": "k" * 30, "perf_client_id": cid, "perf_secret": secret})
    def conn(sid=2, h=O):
        return next(x for x in get("/api/connections", h) if x["id"] == sid)
'''


def run(tmp_path, body):
    import textwrap
    scenario(tmp_path, textwrap.dedent(FAKE) + textwrap.dedent(body))


def test_cached_token_does_not_accept_a_wrong_secret(tmp_path):
    run(tmp_path, r'''
        assert put("acc-a", "secret-a").status_code == 200
        r = add("42", "acc-a", "guess")
        assert r.status_code == 200 and r.json()["check"]["performance"] is None and "не принят" in r.json()["check"]["performance_error"], r.text
        assert r.json()["connection"]["scopes"]["performance"] == "none"
    ''')


def test_one_ads_account_is_not_attached_to_two_shops(tmp_path):
    run(tmp_path, r'''
        assert put("acc-a", "secret-a").status_code == 200
        # чужой владелец: название чужого кабинета не раскрываем, продажи подключаются
        r = add("42", "ACC-A".lower(), "secret-a")
        assert r.status_code == 200 and r.json()["check"]["performance"] is None and "другим пользователем" in r.json()["check"]["performance_error"], r.text
        sid = r.json()["id"]
        assert r.json()["connection"]["scopes"] == {"seller": True, "performance": "none"}
        r = put("acc-a", "secret-a", sid, E); assert r.status_code == 409 and "другим пользователем" in r.text
        # свой второй кабинет: называем, где уже подключён
        second = add("43", "acc-b", "secret-b", O).json()["id"]
        r = put("acc-a", "secret-a", second); assert r.status_code == 409 and "кабинет" in r.text
        assert conn(second)["scopes"]["performance"] is True   # прежний ключ на месте
        # повтор и замена своего же аккаунта проходят; после отключения аккаунт свободен
        assert put("acc-a", "secret-a").status_code == 200 and put("acc-a", "secret-a").status_code == 200
        assert c.delete("/api/sellers/2/performance", headers=O).status_code == 200
        assert put("acc-a", "secret-a", sid, E).status_code == 200
    ''')


def test_accepted_key_is_not_shown_as_confirmed(tmp_path):
    run(tmp_path, r'''
        CALLS.clear()
        assert put("acc-a", "secret-a").status_code == 200
        assert any("принадлежность" in i for i in conn()["status"]["issues"])
        note = get("/api/home?days=14")["shops"][1]["sections"]["ads"]["note"]
        assert "не подтверждена" in note and get("/api/home?days=14")["total"]["drr"] is None
        # только проверка ключа: никаких записей и статистики из рекламного аккаунта
        assert c.post("/api/sellers/2/check", headers=O).status_code == 200
        assert {u.split(".ru")[1] for _, u in CALLS} == {"/api/client/token", "/api/client/campaign"}
        assert put("acc-a", "secret-a", h=M).status_code == 403 and put("acc-a", "secret-a", h=S2).status_code == 404
        assert c.delete("/api/sellers/2/performance", headers=M).status_code == 403
        assert c.delete("/api/sellers/2/performance", headers=S2).status_code == 404
    ''')


def test_network_failure_keeps_the_old_key(tmp_path):
    run(tmp_path, r'''
        assert put("acc-a", "secret-a").status_code == 200
        async def enc(s): return (await s.get(Seller, 2)).perf_enc, (await s.get(Seller, 2)).token_enc
        before = do(enc)
        for status in (500, 429, "html"):   # 200 с не-JSON — тоже не ответ
            MODE["token"] = status; ozon_client.PerfAPI._tokens.clear()
            r = put("acc-b", "secret-b"); assert r.status_code == 502, (status, r.status_code, r.text)
            assert do(enc) == before
    ''')


def test_disconnect_during_a_check_stays_disconnected(tmp_path):
    run(tmp_path, r'''
        assert put("acc-a", "secret-a").status_code == 200
        async def stale(s): (await s.get(Seller, 2)).scopes = json.dumps({"seller": True, "performance": None})
        do(stale)
        async def race():
            async with db.Session() as s:
                seller = await s.get(Seller, 2)
                real = ozon_client.PerfAPI.check
                async def check(self):
                    async with db.Session() as other:   # владелец отключил рекламу, пока шла проверка
                        x = await other.get(Seller, 2)
                        x.perf_enc, x.scopes = None, json.dumps({"seller": True, "performance": "none"})
                        await other.commit()
                    return {"campaigns": 1}
                ozon_client.PerfAPI.check = check
                await m.refresh_connection(seller)
                await s.commit()
                ozon_client.PerfAPI.check = real
        asyncio.run(race())
        assert conn()["scopes"]["performance"] == "none"
    ''')


def test_stored_but_unchecked_key_is_not_reported_as_accepted(tmp_path):
    run(tmp_path, r'''
        assert put("acc-a", "secret-a").status_code == 200
        async def unchecked(s): (await s.get(Seller, 2)).scopes = json.dumps({"seller": True, "performance": None})
        do(unchecked)
        note = get("/api/home?days=14")["shops"][1]["sections"]["ads"]["note"]
        assert "ещё не проверен" in note and "принят" not in note
    ''')
