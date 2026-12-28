"""«Мой бизнес сегодня»: приёмка на синтетике. Каждый сценарий — отдельный процесс со своей базой, сеть закрыта."""
import os
import subprocess
import sys
import textwrap

import pytest

from app import home

ROOT = os.path.dirname(os.path.dirname(__file__))
HEAD = textwrap.dedent(r'''
    import asyncio, json, sys
    from datetime import timedelta
    sys.path.insert(0, "tests")
    import synthetic as syn
    from fastapi.testclient import TestClient
    from sqlalchemy import select, delete, update, func
    from app import coverage, db, ozon_client, runner, wb_client
    from app.models import *
    from app.crypto import encrypt
    syn.block_network()
    asyncio.run(syn.seed())
    import app.main as m
    c = TestClient(m.app)
    def login(l): return {"Authorization": "Bearer " + c.post("/api/login", json={"login": l, "password": l + "-pass-1"}).json()["token"]}
    O, M, S2, E = (login(x) for x in ("owner", "manager", "second", "empty"))
    def get(url, h=O, code=200):
        r = c.get(url, headers=h); assert r.status_code == code, (url, r.status_code, r.text[:300]); return r.json()
    def do(fn): return asyncio.run(syn.edit(fn))
    end = runner.msk_now().date() - timedelta(days=1)
    day = lambda n: (end - timedelta(days=n)).isoformat()
''')


def scenario(tmp_path, body):
    from cryptography.fernet import Fernet
    env = {**os.environ, "DATABASE_URL": f"sqlite+aiosqlite:///{tmp_path}/t.db", "ADMIN_TOKEN": "secret-admin-token",
           "SECRET_KEY": Fernet.generate_key().decode(), "DRY_RUN": "true"}
    r = subprocess.run([sys.executable, "-c", HEAD + textwrap.dedent(body) + "\nprint('OK')"], env=env, capture_output=True, text=True, timeout=180, cwd=ROOT)
    assert r.returncode == 0 and "OK" in r.stdout, r.stderr[-3000:]


def test_acceptance_numbers(tmp_path):
    scenario(tmp_path, r'''
        h = get("/api/home?days=14")
        t = h["total"]
        assert t["orders_sum"] == 984000 and t["complete"] is True and t["delta_pct"] == round((984000 - t["prev_orders_sum"]) / t["prev_orders_sum"] * 100, 1)
        p = {x["platform"]: x for x in h["platforms"]}
        assert (p["wb"]["orders_sum"], p["wb"]["share_pct"]) == (615000, 62.5) and (p["ozon"]["orders_sum"], p["ozon"]["share_pct"]) == (369000, 37.5)
        assert p["wb"]["drr"] == 8.0 and p["wb"]["ad_spend"] == 49200
        assert p["ozon"]["drr"] is None and t["drr"] is None and "не подключена" in t["drr_note"]     # общей ДРР без Ozon нет
        assert sum(r["sum"] for r in h["daily"]) == 984000 and len(h["daily"]) == 14                  # итог не складывается с частями
        assert h["daily"][0]["by_platform"]["wb"] + h["daily"][0]["by_platform"]["ozon"] == h["daily"][0]["sum"]
        # фильтр площадки меняет итог, строки площадок остаются для возврата
        w = get("/api/home?days=14&platform=wb")
        assert w["total"]["orders_sum"] == 615000 and w["total"]["drr"] == 8.0 and len(w["platforms"]) == 2 and len(w["shops"]) == 1
        for n in (7, 14, 30, 90):
            x = get(f"/api/home?days={n}"); assert x["period"]["days"] == n and len(x["daily"]) == n and x["total"]["delta_pct"] is not None
        get("/api/home?days=15", code=422); get("/api/home?platform=avito", code=422)
        x = get(f"/api/home?days=7&compare_from={day(60)}")
        assert x["period"]["compare_from"] == day(60) and x["daily"][0]["prev_day"] == day(60)
    ''')


def test_no_orders_problem_and_its_reason(tmp_path):
    scenario(tmp_path, r'''
        h = get("/api/home?days=14")
        p = next(x for x in h["problems"] if x["kind"] == "ads_no_orders")
        assert p["title"].replace("\u00a0", " ") == "WB · 3 600 ₽ за 14 дней без заказов" and p["amount"] == 3600
        assert p["action"] == {"label": "Разобрать кампанию", "href": "#/shop/1/campaign/501"} and p["confidence"]["level"] == "confirmed"
        assert "убыт" not in (p["title"] + p["reason"]).lower()
        d = get(f"/api/sellers/1/problem?id={p['id']}&days=14")
        assert d["campaign"]["spend"] == 3600 and d["campaign"]["orders"] == 0 and d["campaign"]["clicks"] == 196
        assert d["products"][0]["article"] == "ФИТИЛЬ" and d["products"][0]["cost_price"] == 116
        assert [s["to"] for s in d["funnel"]["steps"]] == ["Клики", "Корзины", "Заказы"] and "клики → корзины" in d["funnel"]["note"]
        man = get(f"/api/sellers/1/problem?id={p['id']}&days=14", M)
        assert "cost_price" not in json.dumps(man) and "profit" not in json.dumps(man["products"])
        # тот же расход, но отчёт с пропуском: вывода об отсутствии заказов нет, есть предупреждение о данных
        async def gap(s): await coverage.mark_days(s, 1, "ads", [day(3)], day(-1), {day(3): "WB не прислал статистику кампании 501"})
        do(gap)
        k = [x["kind"] for x in get("/api/home?days=14")["problems"]]
        assert "ads_no_orders" not in k and "data_ads" in k
        assert get("/api/home?days=14&platform=wb")["total"]["drr"] is None
        assert get(f"/api/sellers/1/problem?id={p['id']}&days=14")["problem"] is None
    ''')


def test_confirmed_zero_missing_report_and_failure(tmp_path):
    scenario(tmp_path, r'''
        async def zero(s): await s.execute(update(SaleDay).where(SaleDay.seller_id == 1).values(orders_qty=0, orders_sum=0, sales_qty=0, sales_sum=0))
        do(zero)
        h = get("/api/home?days=14&shop=1"); sec = h["shops"][0]["sections"]
        assert h["total"]["orders_sum"] == 0 and sec["orders"]["state"] == "ok" and h["total"]["drr"] is None and "делить не на что" in h["total"]["drr_note"]
        assert any(p["kind"] == "ads_no_orders" for p in h["problems"])                               # ноль подтверждён, расход есть
        async def hole(s): await s.execute(delete(DataDay).where(DataDay.seller_id == 1, DataDay.source == "sales", DataDay.day >= day(1)))
        do(hole)
        h = get("/api/home?days=14"); t = h["total"]
        assert t["complete"] is False and t["partial"][0]["id"] == 1 and t["delta_pct"] is None
        assert all(p["share_pct"] is None for p in h["platforms"])
        assert h["shops"][0]["sections"]["drr"]["value"] is None and h["shops"][0]["sections"]["orders"]["state"] == "partial"
        assert h["daily"][-1]["sum"] is None and h["daily"][-3]["sum"] is not None                    # пропуск, а не провал графика
        assert h["problems"][0]["kind"] == "data_sales" and "не ноль продаж" in h["problems"][0]["reason"]
        # сбой сводки одного магазина не обнуляет другой
        real = m.dashboard_view
        async def broken(sid, *a, **k):
            if sid == 1: raise RuntimeError("сбой")
            return await real(sid, *a, **k)
        m.dashboard_view = broken
        h = get("/api/home?days=14")
        assert h["total"]["orders_sum"] == 369000 and h["total"]["excluded"][0]["id"] == 1 and h["shops"][0]["sections"]["orders"]["state"] == "error"
        assert "сбой" not in json.dumps(h["shops"][0], ensure_ascii=False)
    ''')


def test_isolation_roles_and_same_names(tmp_path):
    scenario(tmp_path, r'''
        assert get("/api/home?days=14")["total"]["orders_sum"] == 984000 and get("/api/home?days=14", S2)["total"]["orders_sum"] == 7777000
        for url in ("/api/home?shop=3", "/api/home/journal?shop=3", "/api/sellers/3/problem?id=deficit"):
            get(url, code=404)
        get("/api/home?shop=1", S2, 404)
        assert "ЧУЖО" not in json.dumps([get("/api/home?days=14"), get("/api/home/journal?limit=200")], ensure_ascii=False)
        mine = get("/api/home/journal"); assert any("не применена" in e["title"] and e["result"] == "fail" and "уже другая" in e["detail"] for e in mine)
        man, hm = get("/api/home/journal", M), get("/api/home?days=14", M)
        assert not any(e["title"] == "Настройки кабинета" for e in man) and any("Ставка 390" in e["title"] for e in man)
        assert "profit" not in hm["shops"][0]["sections"] and "payout" not in hm["shops"][0]["sections"] and hm["can_edit"] is False
        assert not any(p["kind"] in ("loss", "ozon_ads") for p in hm["problems"])
        key = next(x["key"] for x in hm["hypotheses"])
        assert c.post("/api/sellers/1/hypotheses", headers=M, json={"key": key, "days": 14, "action": "check"}).status_code == 403
        # смена роли и отзыв доступа действуют сразу
        async def drop(s): await s.execute(delete(User).where(User.login == "manager"))
        do(drop); get("/api/home", M, 401)
        # пустой аккаунт
        e = get("/api/home", E); assert e["total"] is None and e["shops"] == [] and e["problems"] == [] and e["all_shops"] == []
    ''')


def test_currencies_are_not_mixed(tmp_path):
    scenario(tmp_path, r'''
        async def byn(s): await s.execute(update(Seller).where(Seller.id == 1).values(currency="BYN"))
        do(byn)
        h = get("/api/home?days=14")
        assert h["total"]["orders_sum"] == 369000 and "BYN" in h["total"]["excluded"][0]["reason"] and h["total"]["delta_pct"] is None
        assert h["shops"][0]["currency"] == "BYN" and h["shops"][0]["sections"]["orders"]["value"] == 615000
    ''')


def test_hypotheses_view_decision_and_result_are_separate(tmp_path):
    scenario(tmp_path, r'''
        async def count(s): return await s.scalar(select(func.count()).select_from(Hypothesis)), await s.scalar(select(func.count()).select_from(ActionLog))
        before = do(count)
        h = next(x for x in get("/api/home?days=14")["hypotheses"] if x["kind"] == "ctr")
        assert h["status"] == "proposed" and h["title"] == "Сравнить обложки" and h["observation"] == "CTR рекламы: было 5%, стало 3%"
        assert all(h[k] for k in ("metric", "period", "change", "risk", "method", "stop")) and "вероятн" not in json.dumps(h, ensure_ascii=False)
        assert do(count) == before                                                                    # просмотр ничего не записал
        body = {"key": h["key"], "days": 14, "action": "check"}
        r = c.post("/api/sellers/1/hypotheses", headers=O, json=body); assert r.status_code == 200, r.text
        assert c.post("/api/sellers/1/hypotheses", headers=O, json=body).status_code == 409
        assert c.post("/api/sellers/1/hypotheses", headers=S2, json=body).status_code == 404
        hid, chk = r.json()["id"], r.json()["check"]
        assert r.json()["status"] == "check" and chk["enough"] is False
        assert c.patch(f"/api/sellers/1/hypotheses/{hid}", headers=O, json={"status": "confirmed"}).status_code == 409   # данных нет
        async def older(s): await s.execute(update(Hypothesis).values(created_at=now() - timedelta(days=11)))
        do(older)
        r = c.patch(f"/api/sellers/1/hypotheses/{hid}", headers=O, json={"status": "confirmed", "note": "обложка Б"}); assert r.status_code == 200, r.text
        assert r.json()["check"]["value"] == 3.0 and r.json()["check"]["days"] >= 7
        assert c.patch(f"/api/sellers/2/hypotheses/{hid}", headers=O, json={"status": "rejected"}).status_code == 404
        assert [x["status"] for x in get("/api/home?days=14")["hypotheses"] if x["key"] == h["key"]] == ["confirmed"]
        assert any(e["title"] == "Гипотеза: подтверждено" for e in get("/api/home/journal"))
    ''')


def test_ozon_ads_are_separate_from_orders(tmp_path):
    scenario(tmp_path, r'''
        secret = "PERF-SECRET-9"
        async def good(self): return {"campaigns": 1}
        async def bad(self): raise ozon_client.OzonError("401 " + self.client_secret)
        ozon_client.PerfAPI.check = bad
        r = c.put("/api/sellers/2/performance", headers=O, json={"client_id": "cid", "client_secret": secret})
        assert r.status_code == 422 and secret not in r.text and get("/api/home?days=14")["total"]["orders_sum"] == 984000
        ozon_client.PerfAPI.check = good
        r = c.put("/api/sellers/2/performance", headers=O, json={"client_id": "cid", "client_secret": secret})
        assert r.status_code == 200 and secret not in r.text and "cid" not in r.text.replace("cid\":", "")
        h = get("/api/home?days=14"); assert "ещё не подключена" in h["shops"][1]["sections"]["ads"]["note"] and h["total"]["drr"] is None
        assert c.put("/api/sellers/1/performance", headers=O, json={"client_id": "cid", "client_secret": secret}).status_code == 409
        assert c.put("/api/sellers/2/performance", headers=M, json={"client_id": "cid", "client_secret": secret}).status_code == 403
        assert c.delete("/api/sellers/2/performance", headers=O).status_code == 200
        assert any(p["kind"] == "ozon_ads" for p in get("/api/home?days=14")["problems"])
        # новый магазин: ошибка рекламы и половина пары не мешают продажам
        async def ok(self): return {"products": 1}
        async def none(self): return None
        ozon_client.SellerAPI.check, ozon_client.SellerAPI.info, ozon_client.PerfAPI.check = ok, none, bad
        base = {"client_id": "42", "api_key": "k" * 30}
        r = c.post("/api/sellers/ozon", headers=E, json={**base, "perf_client_id": "cid"}); assert r.status_code == 422 and "оба" in r.text
        async def later(sid): pass   # первая загрузка идёт в фоне: здесь проверяем экран до неё
        runner.run_seller = later
        r = c.post("/api/sellers/ozon", headers=E, json={**base, "perf_client_id": "cid", "perf_secret": secret})
        assert r.status_code == 200 and "Магазин добавлен" in r.json()["check"]["performance_error"] and secret not in r.text
        h = get("/api/home", E)
        assert h["shops"][0]["sections"]["orders"]["state"] == "loading" and h["shops"][0]["sections"]["orders"]["value"] is None
        assert [p["kind"] for p in h["problems"]] == ["loading", "ozon_ads"]
    ''')


def test_new_wb_shop_is_loading_not_broken(tmp_path):
    scenario(tmp_path, r'''
        async def add(s): s.add(Seller(id=9, account_id=3, name="Новый", token_enc=encrypt("n" * 40), checked_at=now()))
        do(add)
        h = get("/api/home", E)
        assert h["shops"][0]["sections"]["orders"]["state"] == "loading" and [p["kind"] for p in h["problems"]] == ["loading"]
        async def denied(s): await s.execute(update(Seller).where(Seller.id == 9).values(scopes=json.dumps({"statistics": False, "promotion": True}), created_at=now() - timedelta(days=2)))
        do(denied)
        h = get("/api/home", E)
        assert h["shops"][0]["sections"]["orders"]["state"] == "denied" and h["problems"][0]["urgency"] == 3
    ''')


@pytest.mark.parametrize("cur,prev,word", [
    ({"views": 10000, "clicks": 300, "atbs": 60, "orders": 0}, {"views": 10000, "clicks": 500, "atbs": 100, "orders": 20}, "показы → клики"),
    ({"views": 10000, "clicks": 300, "atbs": 0, "orders": 0}, None, "300 → 0"),
    ({"views": 20, "clicks": 1, "atbs": 0, "orders": 0}, {"views": 30, "clicks": 3, "atbs": 1, "orders": 1}, "рано"),
])
def test_funnel_names_the_broken_step(cur, prev, word):
    f = home.funnel([("views", "Показы"), ("clicks", "Клики"), ("atbs", "Корзины"), ("orders", "Заказы")], cur, prev)
    assert word in f["note"]


def test_small_samples_are_insufficient_not_proposed():
    r = lambda k1, n1, k2, n2: [{"nm_id": 1, "cur": {"clicks": k1, "views": n1}, "prev": {"clicks": k2, "views": n2}}]  # noqa: E731
    assert home.hypotheses("ctr", r(300, 10000, 500, 10000), {})[0]["status"] == "proposed"
    assert home.hypotheses("ctr", r(6, 300, 15, 300), {})[0]["status"] == "insufficient"
    assert home.hypotheses("ctr", r(1, 50, 5, 50), {}) == [] and home.hypotheses("ctr", r(480, 10000, 500, 10000), {}) == []


def test_words_and_ranking():
    assert [home.plural(n, "день", "дня", "дней") for n in (1, 3, 5, 11, 21, 90)] == ["день", "дня", "дней", "дней", "день", "дней"]
    p = [{"id": str(i), "urgency": u, "amount": a, "shop_id": 1} for i, (u, a) in enumerate([(1, 9e6), (2, 100), (3, None), (2, 5000)])]
    assert [x["id"] for x in home.rank(p)] == ["2", "3", "1", "0"]
