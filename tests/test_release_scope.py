"""Граница первого выпуска (agents-hq#327): «Сравнить товары» и «Этикетки» не могут ничего отправить на площадки."""
import ast
from pathlib import Path

APP = Path(__file__).parent.parent / "app"
MODULES = [APP / "compare.py", APP / "compare_api.py", *sorted((APP / "labels").glob("*.py"))]
# всё, через что из приложения уходят запросы, деньги или секреты
FORBIDDEN = {"wb_client", "ozon_client", "ozon_runner", "runner", "budget", "budget_runner", "cluster_runner", "comms_runner",
             "finance_runner", "news_runner", "sales_runner", "factors_runner", "llm", "advisor", "manager", "notify",
             "crypto", "httpx", "requests", "urllib", "socket"}


def _imports(path):
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            for a in node.names:
                yield from a.name.split(".")
        elif isinstance(node, ast.ImportFrom):
            yield from (node.module or "").split(".")
            for a in node.names:
                yield a.name


def test_new_modules_have_no_way_out():
    assert len(MODULES) > 6
    for path in MODULES:
        bad = FORBIDDEN & set(_imports(path))
        # supply_requests: берётся только разбор уже сохранённых штрихкодов
        assert not bad, (path.name, bad)


API = r'''
    from sqlalchemy import select
    from app import db
    from app.models import Base
    calls = []
    import httpx
    async def spy(*a, **k):
        calls.append(a)
        raise AssertionError("запрос наружу")
    httpx.AsyncClient.send = spy

    async def money():
        async with db.Session() as s:
            return {n: sorted(map(str, (await s.execute(select(Base.metadata.tables[n]))).all()))
                    for n in ("items", "bid_changes", "decisions", "budget_rules", "budget_topups", "sellers", "products")}
    before = asyncio.run(money())
    item = {"code": "2000000000015", "name": "Свеча"}
    for url in ("/api/labels/check", "/api/labels/pdf", "/api/labels/preview"):
        r = c.post(url, json={"items": [item]}, headers=O); assert r.status_code == 200, (url, r.text)
        assert c.post(url, json={"items": [item]}).status_code == 401
    r = c.post("/api/labels/layouts", json={"name": "Макет", "items": [item]}, headers=O); assert r.status_code == 200, r.text
    lid = r.json()["id"]
    assert get("/api/labels/layouts/" + lid)["name"] == "Макет"
    get("/api/labels/layouts/" + lid, S2, 404)                  # чужой аккаунт
    get("/api/labels/layouts/" + lid, M, 404)                   # макет личный и внутри аккаунта
    assert [x["id"] for x in get("/api/labels/catalog")] == [1, 2]
    assert get("/api/labels/catalog/1")["total"] == 2
    get("/api/labels/catalog/3", O, 404); get("/api/labels/catalog/1", S2, 404)
    calc = {"common": {"scheme": "fbs", "tax_rate": 6, "buyout": 85, "orders_per_day": 2, "commission": 20, "delivery_fwd": 40, "reverse": 20},
            "items": [{"name": "A", "price": 1000, "cost": 300}], "budget": 50000, "horizon_days": 30}
    assert c.post("/api/compare/calc", json=calc, headers=O).status_code == 200
    get("/api/compare/rates?seller_id=1")
    assert asyncio.run(money()) == before and not calls
    for path in ("/compare", "/labels", "/static/labels.js"):
        assert c.get(path).status_code == 200, path
    for path in ("/static/index.html", "/static/compare.html", "/static/../config.py"):
        assert c.get(path).status_code == 404, path
'''


def test_new_endpoints_keep_money_tables_and_accounts(tmp_path):
    from tests.harness import scenario
    scenario(tmp_path, API)


def test_boundary_economics_by_hand():
    """Выкуп 85 %, СПП 25 %, налог 6 % с цены продавца, FBS: сверено с расчётом на бумаге."""
    from app import compare
    s = {"scheme": "fbs", "tax_rate": 6, "tax_base": "revenue", "buyout": 85, "orders_per_day": 2, "commission": 20,
         "delivery_fwd": 40, "reverse": 20, "currency": "RUB"}
    r = compare.evaluate(s, {"name": "x", "price": 1000, "cost": 300, "spp": 25}, 100_000, 30, 0, {})
    # 1000 − 200 комиссия − 60 налог − 300 закупка − 40/0,85 доставка − 20·0,15/0,85 возврат
    assert round(r["profit_per_buyout"], 2) == 389.41 and r["buyer_price"] == 750 and r["units"] == 51


STALE = r'''
    from datetime import datetime, timedelta, timezone
    from app import db
    from app.models import CommissionRate, TariffWarehouse
    today = datetime.now(timezone.utc).date()
    old, fresh = (today - timedelta(days=8)).isoformat(), (today - timedelta(days=7)).isoformat()
    async def seed():
        async with db.Session() as s:
            s.add_all([CommissionRate(seller_id=1, subject_id=1, subject="Старый", fbw=20, fbs=22, updated_day=old),
                       CommissionRate(seller_id=1, subject_id=2, subject="Свежий", fbw=20, fbs=22, updated_day=fresh),
                       TariffWarehouse(seller_id=1, warehouse="Склад", day=old, delivery_base=50, delivery_liter=10)])
            await s.commit()
    asyncio.run(seed())
    f = get("/api/compare/rates?seller_id=1&scheme=fbw&warehouse=Склад&subject=Старый&volume_l=2")["fields"]
    for k in ("commission", "delivery_fwd"):
        assert f[k]["status"] == "stale" and f[k]["value"] is None and f[k]["suggested"] > 0, (k, f[k])
    assert f["storage_per_day"]["value"] is None                      # нет части тарифа — не ноль
    f = get("/api/compare/rates?seller_id=1&scheme=fbs&subject=Свежий")["fields"]
    assert f["commission"]["status"] == "ok" and f["commission"]["value"] == 22
'''


def test_stale_rates_are_not_substituted(tmp_path):
    from tests.harness import scenario
    scenario(tmp_path, STALE)
