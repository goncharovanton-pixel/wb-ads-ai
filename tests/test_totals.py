"""P0, пп. 8–9: итоги без ложных нулей, расход ровно один раз, роли и изоляция. Синтетика, WB и Ozon — заглушки."""
import os
import subprocess
import sys
import textwrap
from datetime import date

from app import dashboard, dashboard_all

END = date(2026, 12, 27)
CUR = [f"2026-12-{d:02d}" for d in range(21, 28)]
PREV = [f"2026-12-{d:02d}" for d in range(14, 21)]
ALL = set(CUR + PREV)


def sale(nm, day, orders=1000.0, sold=1, returns=0):
    return {"nm_id": nm, "day": day, "orders_qty": 1, "orders_sum": orders, "sales_qty": sold, "sales_sum": 700.0 * sold, "returns_qty": returns}


def build(sales, ads, margins, sales_known=ALL, ads_known=ALL, **kw):
    return dashboard.build(sales, ads, margins, 7, END, sales_known=sales_known, ads_known=ads_known, **kw)


def test_all_known_ad_spend_is_subtracted_once():
    """Маржа А 300, у Б продаж нет, расход Б 450 и маржа неизвестна: итог −150, а не +300."""
    ads = [{"nm_id": 2, "day": "2026-12-25", "spend": 450}]
    r = build([sale(1, "2026-12-25")], ads, {1: 300.0})
    assert r["totals"]["profit"] == -150 and r["profit_coverage_pct"] == 100 and r["profit_incomplete"] is True  # доход Б неизвестен
    t = {p["nm_id"]: p["profit"] for p in dashboard.products_table(
        [sale(1, "2026-12-25")], ads, [], {1: 300.0}, {}, {}, (CUR[0], CUR[-1]), (PREV[0], PREV[-1]))}
    assert t == {1: 300, 2: -450}


def test_unknown_margin_of_sold_goods_makes_profit_incomplete():
    r = build([sale(1, "2026-12-25"), sale(2, "2026-12-25")], [], {1: 300.0})
    assert r["profit_incomplete"] is True and r["profit_coverage_pct"] == 50


def test_missing_report_is_not_zero_revenue():
    r = build([], [], {}, sales_known=set(), ads_known=set())
    t = r["totals"]
    assert t["orders_sum"] is None and t["ad_spend"] is None and t["drr"] is None and t["known"] is False
    assert all(x["orders_sum"] is None for x in r["current"])
    zero = build([], [], {})["totals"]
    assert zero["orders_sum"] == 0 and zero["ad_spend"] == 0 and zero["drr"] is None and zero["known"] is True


def test_gap_in_current_period_gives_no_false_drop():
    known = ALL - {"2026-12-26", "2026-12-27"}
    r = build([sale(1, d) for d in CUR[:5] + PREV], [], {}, sales_known=known)
    assert r["totals"]["orders_sum"] == 5000 and r["totals"]["known_days"] == 5
    assert r["delta"]["orders_sum"] is None and r["current"][-1]["orders_sum"] is None
    r = build([sale(1, d) for d in CUR[:5]], [{"nm_id": 1, "day": d, "spend": 100} for d in CUR], {}, sales_known=known)
    assert r["totals"]["ad_spend"] == 700 and r["totals"]["drr"] is None  # 700 / 5000 завысило бы долю


def test_missing_ads_hide_drr_but_not_orders():
    r = build([sale(1, d) for d in CUR + PREV], [{"nm_id": 1, "day": CUR[0], "spend": 80}], {1: 10.0}, ads_known=ALL - {CUR[3]})
    assert r["totals"]["orders_sum"] == 7000 and r["delta"]["orders_sum"] == 0.0
    assert r["totals"]["drr"] is None and r["delta"]["ad_spend"] is None and r["profit_incomplete"] is True


def test_custom_comparison_dates():
    r = build([sale(1, "2026-12-25"), sale(1, "2026-12-03", 500.0)], [], {}, prev_from=date(2026, 12, 1),
              sales_known=ALL | {f"2026-12-{d:02d}" for d in range(1, 8)})
    assert r["previous"][0]["day"] == "2026-12-01" and r["delta"]["orders_sum"] == 100.0


def test_merge_never_mixes_currency_or_missing_shops():
    a = build([sale(1, d) for d in CUR + PREV], [], {})
    b = build([sale(1, d, 50.0) for d in CUR + PREV], [], {})
    none = build([], [], {}, sales_known=set(), ads_known=set())
    m = dashboard_all.merge([({"id": 1, "name": "А", "currency": "RUB"}, a), ({"id": 2, "name": "Б", "currency": "BYN"}, b),
                             ({"id": 3, "name": "В"}, none), ({"id": 4, "name": "Г"}, None)])
    assert m["totals"]["orders_sum"] == 7000 and [x["id"] for x in m["excluded"]] == [2, 3, 4]
    assert m["delta"]["orders_sum"] is None  # охват неполный — общей динамики нет


SCRIPT = textwrap.dedent(r'''
    import asyncio, json
    from datetime import timedelta
    from fastapi.testclient import TestClient
    from fastapi.routing import APIRoute
    from app import coverage, db, ozon_client, runner, wb_client
    from app.crypto import encrypt
    from app.models import *
    from app.models import Base
    import app.main as m

    calls = []
    async def forbidden(self, *a, **k):
        calls.append(a); raise wb_client.WBError("в тесте сети нет")
    wb_client.WBClient._call = forbidden
    async def scopes(tok):
        calls.append(("scopes", tok)); return {k: True for k in wb_client.SCOPES}
    async def info(tok): return None
    wb_client.check_scopes, wb_client.seller_info = scopes, info
    async def ok(self): return {"products": 1}
    async def none(self): return None
    async def no_net(self, path, body=None, method="POST"): raise ozon_client.OzonNetworkError(path + ": Ozon не ответил (заглушка)")
    ozon_client.SellerAPI.call = no_net
    ozon_client.SellerAPI.check, ozon_client.SellerAPI.info = ok, none

    end = runner.msk_now().date() - timedelta(days=1)
    day = lambda n: (end - timedelta(days=n)).isoformat()
    async def seed():
        async with db.engine.begin() as c:
            await c.run_sync(Base.metadata.create_all)
        async with db.Session() as s:
            s.add(Account(id=1, name="Владелец", kind="platform", max_cabinets=100)); s.add(Account(id=2, name="Другой", kind="tester"))
            from app.auth import hash_password
            s.add(User(login="man", name="", role="manager", account_id=1, password_hash=hash_password("manager-pass")))
            s.add(User(login="other", name="", role="owner", account_id=2, password_hash=hash_password("other-pass-1")))
            wb = Seller(id=1, account_id=1, name="Магазин", token_enc=encrypt("w" * 40), checked_at=now())
            oz = Seller(id=2, account_id=1, name="Магазин", platform="ozon", ext_id="555", token_enc=encrypt("OZON-KEY-" + "z" * 20), checked_at=now())
            un = Seller(id=3, account_id=1, name="Новый", token_enc=encrypt("n" * 40), checked_at=now())
            s.add_all([wb, oz, un])
            for n in range(180):
                s.add(SaleDay(seller_id=1, nm_id=1, day=day(n), orders_qty=1, orders_sum=1000, sales_qty=1, sales_sum=700))
                s.add(AdDay(seller_id=1, nm_id=1, day=day(n), spend=100))
            await coverage.mark_days(s, 1, "sales", [day(n) for n in range(180)], (end + timedelta(days=1)).isoformat())
            await coverage.mark_days(s, 1, "ads", [day(n) for n in range(180)], (end + timedelta(days=1)).isoformat())
            s.add(Product(seller_id=1, nm_id=1, margin=77771, margin_gross=77772, cost_price=77773, breakeven_drr=77774, recommended_drr=77775))
            s.add(CostPrice(seller_id=1, nm_id=1, valid_from="2026-01-01", cost=77773))
            a = AiLog(seller_id=1, kind="chat", user="admin", question="прибыль?", answer="прибыль 77776"); s.add(a)
            await s.flush()
            s.add(MemoryNote(seller_id=1, kind="fact", text="маржа 77777", source="ai", log_id=a.id))
            s.add(MemoryNote(seller_id=1, kind="rule", text="правило владельца", source="owner"))
            await s.commit()
    asyncio.run(seed())
    c = TestClient(m.app)
    def login(l, p): return {"Authorization": "Bearer " + c.post("/api/login", json={"login": l, "password": p}).json()["token"]}
    A, M, T = login("admin", "secret-admin-token"), login("man", "manager-pass"), login("other", "other-pass-1")

    # периоды 7/14/30/90: ровно столько закрытых суток, расход и заказы совпадают по охвату
    for n in (7, 14, 30, 90):
        d = c.get(f"/api/sellers/1/dashboard?days={n}", headers=A).json()
        assert d["days"] == n and d["to"] == end.isoformat() and d["totals"]["orders_sum"] == 1000 * n
        assert d["totals"]["drr"] == 10.0 and d["delta"]["orders_sum"] == 0.0, (n, d["delta"])
        assert d["finance_period"]["from"] == d["from"] and d["finance_period"]["to"] == d["to"]
    assert c.get("/api/sellers/1/dashboard?days=7&compare_from=вчера", headers=A).status_code == 422

    # не загруженные магазины не превращаются в ноль и не дают общей динамики
    s = c.get("/api/summary?days=7", headers=A).json()
    assert s["totals"]["orders_sum"] == 7000 and s["totals"]["complete"] is False and s["delta"] == {}
    rows = {x["id"]: x for x in s["shops"]}
    assert rows[3]["totals"]["orders_sum"] is None and "не загружены" in rows[3]["data"]["excluded"] and rows[1]["share_pct"] is None
    one = c.get("/api/sellers/3/dashboard", headers=A).json()
    assert one["totals"]["orders_sum"] is None and "не загружено" in one["gaps"]["sales"]

    # команды WB не уходят с ключом Ozon, а «Обновить» у Ozon не зовёт WB
    calls.clear()
    r = c.post("/api/sellers/2/refresh", headers=A)
    assert r.status_code == 200 and r.json()["platform"] == "ozon" and "WB" not in r.json()["message"]
    assert c.get("/api/sellers/2/token", headers=A).status_code == 409
    assert c.put("/api/sellers/2/token", headers=A, json={"token": "x" * 30}).status_code == 409
    assert c.get("/api/sellers/2/budgets", headers=A).status_code == 409
    assert calls == []

    # чужой аккаунт: 404 на каждом адресе с номером кабинета
    n = 0
    for route in m.app.routes:
        if isinstance(route, APIRoute) and "{seller_id}" in route.path:
            url = route.path.replace("{seller_id}", "1")
            for p in ("nm_id", "advert_id", "cid", "entry_id", "note_id", "key", "hid"):
                url = url.replace("{" + p + "}", "1")
            for method in route.methods:
                r = c.request(method, url, headers=T); n += 1
                assert r.status_code == 404, (method, url, r.status_code)
    assert n > 60
    assert c.get("/api/summary", headers=T).json()["shops"] == [] and c.get("/api/sellers", headers=T).json() == []

    # менеджер: ни маржи, ни себестоимости, ни разговоров руководителя — ни на одном экране
    for route in m.app.routes:
        if isinstance(route, APIRoute) and "GET" in route.methods and route.path.startswith("/api") and "{" not in route.path.replace("{seller_id}", ""):
            r = c.get(route.path.replace("{seller_id}", "1"), headers=M, params={"nm_id": 1, "advert_id": 1})
            assert "7777" not in r.text, route.path
            assert "OZON-KEY" not in r.text and "token_enc" not in r.text, route.path
    mem = c.get("/api/sellers/1/memory", headers=M).json()
    assert [x["text"] for x in mem["notes"]] == ["правило владельца"] and mem["log"] == []
    seen = {}
    async def reply(digest, messages): seen.update(digest); return "ответ"
    m.manager.reply = reply
    async def nothing(*a, **k): return []
    m.memory.extract = nothing
    assert c.post("/api/sellers/1/manager", headers=M, json={"messages": [{"role": "user", "content": "?"}]}).status_code == 200
    assert "7777" not in json.dumps(seen, default=str) and "finance_30d" not in seen
    # отзыв прав: удалённый пользователь теряет доступ сразу
    uid = [u["id"] for u in c.get("/api/users", headers=A).json() if u["login"] == "man"][0]
    assert c.delete(f"/api/users/{uid}", headers=A).status_code == 200
    assert c.get("/api/sellers/1/dashboard", headers=M).status_code == 401
    print("OK")
''')


def test_api_totals_roles_and_isolation(tmp_path):
    from cryptography.fernet import Fernet
    env = {**os.environ, "DATABASE_URL": f"sqlite+aiosqlite:///{tmp_path}/t.db", "ADMIN_TOKEN": "secret-admin-token",
           "SECRET_KEY": Fernet.generate_key().decode(), "DRY_RUN": "true"}
    r = subprocess.run([sys.executable, "-c", SCRIPT], env=env, capture_output=True, text=True, timeout=180,
                       cwd=os.path.dirname(os.path.dirname(__file__)))
    assert r.returncode == 0 and "OK" in r.stdout, r.stderr[-3000:]
