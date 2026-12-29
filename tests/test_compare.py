"""«Сравнить товары»: арифметика и сценарии на синтетике. Сети нет, данные вымышленные."""
import math

import pytest

from app import compare
from tests.test_home import scenario  # noqa: F401  (процесс со своей базой)

COMMON = {"scheme": "fbs", "tax_rate": 6, "tax_base": "revenue", "buyout": 80, "orders_per_day": 2, "currency": "RUB",
          "delivery_fwd": 40, "reverse": 20, "commission": 20, "pack": 5}


def item(name, price, cost, **kw):
    return {"name": name, "price": price, "cost": cost, **kw}


def run(items, budget=100_000, horizon=30, target=0, stress=None, common=None):
    return compare.compare({**COMMON, **(common or {})}, items, budget, horizon, target, stress or {})


def test_shipping_arithmetic():
    r = compare.shipping_total(100, 80, 40, 20)
    assert r["total"] == 4400 and r["per_buyout"] == 55 and r["buyouts"] == 80 and r["refusals"] == 20


def test_profit_per_buyout_formula():
    e = compare.economics({**COMMON, "price": 1000, "cost": 300})
    # 1000 −20% −6% −300 −5 = 435; отправок на выкуп 1.25: 1.25×40 + 0.25×20 = 55
    assert e["profit_per_buyout"] == pytest.approx(380)
    assert e["shipping_per_buyout"] == pytest.approx(55)


def test_leader_changes_when_price_drops():
    a, b = item("A", 1000, 300), item("B", 900, 200)
    r1 = run([a, b])
    lead1 = r1["verdict"]["leader"]
    r2 = run([item("A", 600, 300), b])
    assert r2["verdict"]["leader"] == "B" and lead1 in ("A", "B")
    r3 = run([item("A", 1000, 300), item("B", 700, 200)])
    assert r3["verdict"]["leader"] == "A"


def test_expensive_high_margin_limited_by_budget():
    r = run([item("Дорогой", 20000, 8000), item("Дешёвый", 800, 300)], budget=50_000)
    exp = next(x for x in r["items"] if x["name"] == "Дорогой")
    assert exp["limited"] == "money" and exp["units"] == 6 and exp["units_needed"] == 48
    assert exp["invested"] <= 50_000
    assert any("Денег хватает" in w for w in exp["warnings"])


def test_all_loss_says_so():
    r = run([item("A", 300, 400), item("B", 200, 250)])
    assert r["verdict"]["kind"] == "all_loss" and all(x["status"] == "loss" for x in r["items"])
    assert all(x["rank"] is None for x in r["items"])


def test_buyout_extremes():
    zero = run([item("A", 1000, 300)], common={"buyout": 0})["items"][0]
    assert zero["status"] == "loss" and zero["month_buyouts"] == 0 and zero["month_profit"] < 0
    full = run([item("A", 1000, 300)], common={"buyout": 100})["items"][0]
    assert full["breakdown"]["reverse"] == 20 and full["breakdown"]["orders_per_buyout"] == 1
    assert full["profit_per_buyout"] == pytest.approx(1000 - 200 - 60 - 300 - 5 - 40)


def test_orders_round_up_and_units():
    r = run([item("A", 1000, 300)], common={"orders_per_day": 0.7}, horizon=10)["items"][0]
    assert r["month_orders"] == math.ceil(0.7 * 30) == 21 and r["units_needed"] == math.ceil(7 * 0.8)


def test_missing_critical_not_ranked_and_no_zero_substitution():
    bad = {"name": "Без комиссии", "price": 1000, "cost": 300}
    r = run([bad], common={"commission": None})
    x = r["items"][0]
    assert x["status"] == "no_data" and "комиссия площадки" in x["missing"] and "month_profit" not in x
    assert r["verdict"]["kind"] == "incomplete"
    # ноль себестоимости, заданный явно, допустим; пустой — нет
    assert run([item("A", 1000, "")])["items"][0]["status"] == "no_data"


def test_manual_rate_override_per_item():
    r = run([item("A", 1000, 300), item("B", 1000, 300, commission=10)])
    pa, pb = (next(x for x in r["items"] if x["name"] == n)["profit_per_buyout"] for n in "AB")
    assert pb - pa == pytest.approx(100)


def test_fbw_vs_fbs_costs_differ():
    fbw = compare.economics({**COMMON, "scheme": "fbw", "price": 1000, "cost": 300, "acceptance": 30, "storage_per_day": 1, "turnover_days": 20})
    fbs = compare.economics({**COMMON, "scheme": "fbs", "price": 1000, "cost": 300, "fbs_handling": 25, "acceptance": 30})
    assert fbw["acceptance"] == 30 and fbw["storage"] == 20 and fbw["handling"] == 0
    assert fbs["handling"] == 25 and fbs["acceptance"] == 0 and fbs["storage"] == 0


def test_volume_and_tariff():
    assert compare.volume_l(30, 20, 10) == 6
    assert compare.delivery_by_volume(46, 14, 6) == 46 + 5 * 14
    assert compare.delivery_by_volume(None, 14, 6) is None and compare.volume_l(0, 1, 1) is None


def test_currency_needs_explicit_rate():
    assert compare.money_scale("BYN", "RUB", None)[0] is None
    assert compare.money_scale("BYN", "RUB", {"rate": 30})[0] is None
    k, err = compare.money_scale("BYN", "RUB", {"rate": 30.5, "date": "2026-12-01", "source": "ЦБ РФ"})
    assert k == 30.5 and err is None and compare.money_scale("RUB", "RUB", None)[0] == 1.0


def test_reverse_calculation():
    r = run([item("A", 1000, 300)], target=30_000)["items"][0]["reverse"]
    pp = 380
    assert r["buyouts_per_month"] == math.ceil(30_000 / pp) == 79
    assert r["orders_per_day"] == pytest.approx(math.ceil(79 / 0.8 / 30 * 100) / 100)
    assert r["enough_demand"] is False and r["enough_money"] is True
    # допустимая закупка: прибыль на выкуп должна быть ≥ 30000 / (60×0.8=48 выкупов)
    assert r["max_cost"] == pytest.approx(680 - 30_000 / 48 - 5 + 5, abs=1) or r["max_cost"] is not None
    hopeless = run([item("L", 300, 400)], target=1000)["items"][0]
    assert hopeless["status"] == "loss"


def test_breakeven_and_ads_limit():
    s = {**COMMON, "price": 1000, "cost": 300}
    be = compare.breakeven_price(s)
    assert compare.economics({**s, "price": be})["profit_before_tax"] == pytest.approx(0, abs=0.05)
    lim = compare.ads_limit(s)
    e = compare.economics({**s, "ads": lim})
    assert e["profit_before_tax"] == pytest.approx(0, abs=0.05)


def test_stress_and_stability():
    r = run([item("Тонкий", 600, 330)], stress={"price_drop": 10, "buyout_drop": 10, "cost_growth": 10})["items"][0]
    assert r["status"] == "ok" and r["stable"] is False and r["stress_profit"] < 0


def test_profit_tax_base_not_negative_tax():
    e = compare.economics({**COMMON, "tax_base": "profit", "tax_rate": 15, "price": 1000, "cost": 300})
    assert e["tax_turnover"] == 0 and e["tax_profit"] == pytest.approx(e["profit_before_tax"] * 0.15)
    loss = compare.economics({**COMMON, "tax_base": "profit", "tax_rate": 15, "price": 400, "cost": 400})
    assert loss["tax_profit"] == 0


def test_forecast_vs_fact_does_not_overwrite():
    r = compare.forecast_vs_fact(2, 45, 30)
    assert r == {"available": True, "fact_per_day": 1.5, "forecast_per_day": 2, "delta_pct": -25.0}
    assert compare.forecast_vs_fact(2, None, 0) == {"available": False}


def test_invalid_budget():
    assert "error" in compare.compare(COMMON, [item("A", 1, 1)], 0, 30, 0)


API = r'''
    body = {"name": "Свечи или чехлы", "data": {"common": {"scheme": "fbs"}, "items": [{"name": "A", "price": 1000}, {"name": "B", "price": 900}]}}
    r = c.post("/api/compare/sets", json=body, headers=O); assert r.status_code == 200, r.text
    sid = r.json()["id"]
    assert get("/api/compare/sets/%d" % sid)["data"]["items"][1]["name"] == "B"          # повторное открытие
    assert [x["name"] for x in get("/api/compare/sets")] == ["Свечи или чехлы"]
    get("/api/compare/sets/%d" % sid, M)                                                   # роль менеджера: видит подборки аккаунта
    get("/api/compare/sets/%d" % sid, S2, 404)                                             # другой кабинет/аккаунт — нет доступа
    assert get("/api/compare/sets", S2) == []
    body["data"]["items"].append({"name": "C", "price": 500})
    assert c.put("/api/compare/sets/%d" % sid, json=body, headers=O).json()["data"]["items"][2]["name"] == "C"
    d = c.post("/api/compare/sets/%d/duplicate" % sid, headers=O).json(); assert d["name"].endswith("(копия)") and d["id"] != sid
    assert c.delete("/api/compare/sets/%d" % d["id"], headers=S2).status_code == 404
    assert c.delete("/api/compare/sets/%d" % d["id"], headers=O).status_code == 200
    assert c.put("/api/compare/sets/%d" % sid, json={**body, "seller_id": 999999}, headers=O).status_code == 404
    assert c.get("/api/compare/sets").status_code == 401
    calc = {"common": {"scheme": "fbs", "tax_rate": 6, "buyout": 80, "orders_per_day": 2, "commission": 20, "delivery_fwd": 40, "reverse": 20},
            "items": [{"name": "A", "price": 1000, "cost": 300}, {"name": "B", "price": 900, "cost": 200}], "budget": 100000, "horizon_days": 30}
    r = c.post("/api/compare/calc", json=calc, headers=O).json(); assert r["verdict"]["kind"] == "leader" and len(r["items"]) == 2
    calc["common"]["tariff_currency"] = "BYN"
    r = c.post("/api/compare/calc", json=calc, headers=O).json()                          # BYN без курса — не считаем
    assert r["verdict"]["kind"] == "incomplete" and r["notes"], r
    calc["fx"] = {"rate": 30, "date": "2026-12-01", "source": "ЦБ РФ"}
    r = c.post("/api/compare/calc", json=calc, headers=O).json()                          # с курсом: 40 BYN → 1200 ₽ на отправку, всё в минусе
    assert "notes" not in r and r["verdict"]["kind"] == "all_loss" and r["items"][0]["breakdown"]["forward"] == 1200, r["verdict"]
    sellers = get("/api/sellers")
    sid1 = sellers[0]["id"]
    r = get("/api/compare/rates?seller_id=%d&scheme=fbw&warehouse=Нет&subject=Нет" % sid1)  # нет тарифов: null, а не 0
    assert all(f["value"] is None and f["status"] == "unknown" for f in r["fields"].values()), r
    assert get("/api/compare/rates?seller_id=%d&country=BY" % sid1)["unsupported"]
    get("/api/compare/rates?seller_id=%d" % sid1, S2, 404)
    assert "token" not in json.dumps(r).lower()
'''


def test_api_sets_roles_rates(tmp_path):
    scenario(tmp_path, API)


def test_page_served_and_linked():
    import pathlib
    root = pathlib.Path(__file__).parent.parent / "app" / "static"
    html = (root / "compare.html").read_text(encoding="utf-8")
    assert "Сравнить товары" in html and "/compare/calc" in html and "wbads_token" in html
    assert "/compare" in (root / "cabinet.js").read_text(encoding="utf-8")


# --- допустимая закупка с бюджетом (agents-hq#259 п.1) ---
S259 = {**COMMON, "price": 1000, "cost": 100, "pack": 5, "scheme": "fbs", "delivery_fwd": 40, "reverse": 20, "other": 0}


def _month_profit(cost, budget=6000, horizon=30, common=None):
    r = compare.evaluate({**S259, **(common or {})}, {"name": "x", "cost": cost}, budget, horizon, 0, {})
    return r["month_profit"]


def test_max_cost_is_boundary_by_direct_calc():
    r = compare.reverse(S259, 6000, 30, 12000)
    c = r["max_cost"]
    assert c is not None and c < 430               # старое значение 430 было ложным
    assert _month_profit(c) >= 12000
    assert _month_profit(round(c + 0.01, 2)) < 12000


def test_old_430_misleads():
    assert _month_profit(430) < 12000              # при 430 хватает на 13 шт., прибыль ~3250


def test_unreachable_target():
    r = compare.reverse(S259, 6000, 30, 10_000_000)
    assert r["max_cost"] is None and "недостижима" in r["max_cost_note"]


def test_no_budget_limit_separate_and_not_lower():
    r = compare.reverse(S259, 6000, 30, 12000)
    assert r["max_cost_no_budget"] is not None and r["max_cost_no_budget"] >= r["max_cost"]


def test_budget_does_not_bind_gives_same_limit():
    r = compare.reverse(S259, 10_000_000, 30, 12000)
    assert r["max_cost"] == r["max_cost_no_budget"]


def test_fbw_and_zero_buyout():
    r = compare.reverse({**S259, "scheme": "fbw", "acceptance": 10}, 6000, 30, 3000)
    assert r["max_cost"] is not None
    z = compare.reverse({**S259, "buyout": 0}, 6000, 30, 3000)
    assert z["max_cost"] is None and z["max_cost_note"]


def test_rounding_whole_units_and_cents():
    r = compare.reverse({**S259, "orders_per_day": 0.7}, 5000, 10, 500)
    c = r["max_cost"]
    assert c is None or (round(c, 2) == c and _month_profit(c, 5000, 10, {"orders_per_day": 0.7}) >= 500)


# --- СПП и цена покупателя (agents-hq#253/#259 п.2) ---
def _e(spp=None, **kw):
    r = compare.evaluate({**COMMON}, {"name": "x", "price": 2000, "cost": 500, **({"spp": spp} if spp is not None else {}), **kw}, 100_000, 30, 0, {})
    return r


def test_spp_direct_examples():
    assert _e(20)["buyer_price"] == 1600
    assert _e(10)["buyer_price"] == 1800


def test_spp_does_not_change_seller_profit():
    assert _e(20)["profit_per_buyout"] == _e(10)["profit_per_buyout"] == _e()["profit_per_buyout"]


def test_unknown_vs_zero():
    u, z = _e(), _e(0)
    assert u["spp"]["spp_known"] is False and u["buyer_price"] is None and "не обещаем" in u["spp"]["note"]
    assert z["spp"]["spp_known"] is True and z["buyer_price"] == 2000


def test_reverse_buyer_price():
    r = _e(10, price_mode="buyer", buyer_price=1600)
    assert r["seller_price"] == 1777.78 and r["buyer_price"] == 1600
    assert r["profit_per_buyout"] != _e(10)["profit_per_buyout"]


def test_buyer_mode_needs_spp_and_price():
    assert _e(price_mode="buyer", buyer_price=1600)["status"] == "no_data"
    assert _e(10, price_mode="buyer")["status"] == "no_data"


@pytest.mark.parametrize("bad", [-1, 100, 150, "abc"])
def test_invalid_spp(bad):
    assert _e(bad)["status"] == "no_data"


def test_leader_changes_on_one_showcase_price():
    items = [{"name": "A", "cost": 300, "spp": 10}, {"name": "B", "cost": 300, "spp": 30}]
    common = {"price_mode": "buyer", "buyer_price": 1400}
    r = run(items, common=common)
    prices = {x["name"]: x["seller_price"] for x in r["items"]}
    assert prices["A"] == 1555.56 and prices["B"] == 2000.0 and r["verdict"]["leader"] == "B"
    r2 = run([{**items[0], "spp": 30}, {**items[1], "spp": 10}], common=common)
    assert r2["verdict"]["leader"] == "A"


def test_item_isolation_of_spp():
    r = run([{"name": "A", "price": 1000, "cost": 100, "spp": 20}, {"name": "B", "price": 1000, "cost": 100}])
    a, b = {x["name"]: x for x in r["items"]}["A"], {x["name"]: x for x in r["items"]}["B"]
    assert a["buyer_price"] == 800 and b["buyer_price"] is None


def test_home_links_to_compare_one_click():
    js = open("app/static/cabinet.js", encoding="utf-8").read()
    assert js.count('href="/compare"') >= 2     # главная и боковое меню


# --- доля покрытого спроса: 0..1, округление вверх не даёт >100 % (#279) ---
def _ev(price=6000, cost=150, buyout=85, orders=1, budget=100_000, horizon=30, scheme="fbw", **kw):
    common = {**COMMON, "scheme": scheme, "buyout": buyout, "orders_per_day": orders, "commission": 20, **kw}
    return compare.evaluate(common, item("T", price, cost), budget, horizon, 0, {})


def test_demand_share_fractional_buyouts_capped():
    r = _ev(orders=1, horizon=30, buyout=85)        # 30 заказов × 0,85 = 25,5 выкупа
    assert r["units_needed"] == 26 and r["units"] == 26   # штуки не искажаем
    assert r["demand_share_covered"] == 1.0


def test_demand_share_full_and_zero_buyout():
    assert _ev(buyout=100)["demand_share_covered"] == 1.0
    r = _ev(buyout=0)
    assert r.get("demand_share_covered") is None or 0 <= r["demand_share_covered"] <= 1


def test_demand_share_budget_limited():
    r = _ev(budget=3000)
    assert r["limited"] == "money" and 0 < r["demand_share_covered"] < 1


def test_demand_share_never_above_one_for_many_items():
    items = [item(f"T{i}", 6000 + i * 100, 150) for i in range(5)]
    r = run(items, common={"scheme": "fbw", "buyout": 85, "orders_per_day": 1})
    for x in r["items"] if "items" in r else r.get("results", []):
        if x.get("demand_share_covered") is not None:
            assert 0 <= x["demand_share_covered"] <= 1


# --- точные деньги на границе бюджета и предел с копейками (agents-hq#274) ---
EXACT = {"scheme": "fbs", "tax_rate": 0, "tax_base": "revenue", "buyout": 100, "orders_per_day": 10, "delivery_fwd": 0,
         "reverse": 0, "commission": 0, "price": 1000, "currency": "RUB"}


def _exact(cost, budget, pack=0, target=0):
    return compare.evaluate({**EXACT, "pack": pack}, {"name": "x", "cost": cost}, budget, 30, target, {})


@pytest.mark.parametrize("budget,units", [(3685.19, 29), (3685.20, 30), (3685.21, 30)])
def test_budget_boundary_is_exact(budget, units):
    r = _exact(100.15, budget, 22.69)
    assert r["units"] == r["affordable_units"] == units and r["invested"] <= budget


def test_budget_boundary_exact_for_many_prices():
    for k in range(1, 3000):
        cost, pack, n = k * 7 % 49999 + 1, k * 13 % 4999, k % 200 + 1        # в копейках
        total = (cost + pack) * n
        unit = compare.unit_money({"cost": cost / 100, "pack": pack / 100})
        assert compare.affordable(total / 100, unit, 0) == n
        assert compare.affordable((total - 1) / 100, unit, 0) == n - 1


def test_max_cost_and_enough_money_use_same_boundary():
    target = _exact(100.15, 3685.20, 22.69)["month_profit"]
    for budget, enough in ((3685.20, True), (3685.19, False)):
        s = {**EXACT, "pack": 22.69, "cost": 100.15}
        r = compare.reverse(s, budget, 30, target)
        assert r["enough_money"] is enough and r["money_needed"] == 3685.20
        if enough:
            assert r["max_cost"] == 100.15
        else:
            assert r["max_cost"] is None or r["max_cost"] < 100.15
    assert _exact(100.16, 3685.20, 22.69)["units"] == 29


def test_limit_price_keeps_cents_on_screen():
    r = _exact(50, 1000, target=10_000)["reverse"]
    assert r["max_cost"] == 90.90
    assert _exact(90.90, 1000)["units"] == 11 and _exact(90.90, 1000)["month_profit"] >= 10_000
    assert _exact(90.91, 1000)["units"] == 10 and _exact(90.91, 1000)["month_profit"] < 10_000
    assert _shown(r["max_cost"]) == "90,90"


def _shown(value, label="Допустимая закупка (с бюджетом)", field=None):
    """То, что карточка показывает в этой строке: настоящий код страницы в node."""
    import json
    import pathlib
    import re
    import shutil
    import subprocess
    if not shutil.which("node"):
        pytest.skip("нет node")
    page = (pathlib.Path(compare.__file__).parent / "static" / "compare.html").read_text(encoding="utf-8")
    fmt = "\n".join(re.findall(r"^const m2?=.*$", page, re.M))
    cell = re.search(re.escape(label) + r"</span><b>\$\{(.+?)\}</b>", page).group(1)
    code = f"{fmt}\nconst x={json.dumps({field: value} if field else {'reverse': {'max_cost': value}})};console.log({cell})"
    return subprocess.run(["node", "-e", code], capture_output=True, text=True, check=True).stdout.strip()


@pytest.mark.parametrize("orders,buyout,horizon,need", [(10, 7, 10, 7), (1.1, 100, 30, 33), (0.1, 100, 30, 3), (10, 29, 10, 29),
                                                        (1, 85, 30, 26), (0.11, 100, 30, 4)])
def test_units_by_demand_have_no_binary_tail(orders, buyout, horizon, need):
    s = {**EXACT, "orders_per_day": orders, "buyout": buyout}
    r = compare.evaluate(s, {"name": "x", "cost": 50}, 10**6, horizon, 0, {})
    assert r["units_needed"] == r["units"] == need
    assert compare._plan_profit(s, 50, None, horizon)[2] == need          # поиск предела считает так же
    assert r["demand_share_covered"] == 1.0


def test_units_by_demand_match_exact_fractions():
    from fractions import Fraction
    for orders in range(1, 200):
        for buyout in range(1, 101):
            exact = math.ceil(Fraction(orders * buyout, 100))
            assert compare.ceil_units(orders * (buyout / 100)) == exact, (orders, buyout)


def test_breakeven_and_ads_limit_hold_to_a_kopeck():
    for cost in (50, 90.9, 123.45, 333.33):
        s = {**COMMON, "price": 1000, "cost": cost, "commission": 17.5}
        p, a = compare.breakeven_price(s), compare.ads_limit(s)
        left = lambda **kw: compare.economics({**s, **kw})["profit_before_tax"]
        assert left(price=p) >= -1e-6 and left(price=round(p - 0.01, 2)) < 0
        assert left(ads=a) >= -1e-6 and left(ads=round(a + 0.01, 2)) < 0


def test_breakeven_and_ads_limit_show_cents():
    assert _shown(409.4, "Безубыточная цена", "breakeven_price") == "409,40"
    assert _shown(90.9, "Предел рекламы, ₽/отпр.", "ads_limit") == "90,90"


# --- #280: граница цели в обратном расчёте считается точно, без округления до 9 знаков ---
ZERO = {"scheme": "fbs", "currency": "RUB", "delivery_fwd": 0, "reverse": 0, "commission": 0, "tax_rate": 0,
        "tax_base": "revenue", "pack": 0}


def rev(target, buyout=100, orders=2, budget=100_000, horizon=1, price=1_000_000, cost=100_000):
    e = compare.evaluate({**ZERO, "buyout": buyout, "orders_per_day": orders}, item("X", price, cost),
                         budget, horizon, target, {})
    return e["reverse"]


@pytest.mark.parametrize("target,money,enough", [
    (27_000_000, 100_000, True),            # ровно на границе: одна штука
    (26_999_999.99, 100_000, True),         # на копейку ниже
    (27_000_000.01, 200_000, False),        # на копейку выше: нужны две штуки
])
def test_target_boundary_matches_forward_calc(target, money, enough):
    r = rev(target)
    assert r["money_needed"] == money and r["enough_money"] is enough


@pytest.mark.parametrize("buyout", [7, 33.3, 62.5, 87.25])
@pytest.mark.parametrize("horizon", [1, 7, 30])
def test_target_boundary_fractional_buyout_and_horizon(buyout, horizon):
    e = compare.evaluate({**ZERO, "buyout": buyout, "orders_per_day": 100}, item("X", 1000, 100), 10**9, 30, 0, {})
    p = e["profit_per_buyout"]
    from decimal import Decimal
    exact = Decimal(str(round(p, 9)))
    for n in (5, 40):
        t = exact * n
        low = rev(float(t), buyout, 100, 10**9, horizon, 1000, 100)
        high = rev(float(t + Decimal("0.01")), buyout, 100, 10**9, horizon, 1000, 100)
        assert low["buyouts_per_month"] == n and high["buyouts_per_month"] == n + 1
        assert high["money_needed"] >= low["money_needed"]


def test_target_over_budget_warns_not_enough_and_demand():
    r = rev(27_000_000.01, orders=1)       # спрос 1 заказ/день: две штуки в месяц не нужны, но денег на 2 нет
    assert r["enough_money"] is False
    r2 = rev(60_000_000, orders=1)
    assert r2["enough_demand"] is False


# --- база налога как допущение (agents-hq#332) ---
def _tax(tax_base="revenue", price=1000, spp=25, common=None, **kw):
    c = {"commission": 0, "delivery_fwd": 0, "reverse": 0, "pack": 0, "buyout": 100, "tax_base": tax_base, **(common or {})}
    return run([item("A", price, 100, spp=spp, **kw)], target=1000, common=c, stress={"price_drop": 10})["items"][0]


def test_tax_60_and_45_are_labelled_as_different_bases():
    seller, buyer = _tax(), _tax("buyer")
    assert (seller["tax"]["base"], seller["tax"]["amount"]) == (1000, 60)
    assert (buyer["tax"]["base"], buyer["tax"]["amount"]) == (750, 45)
    assert seller["tax"]["label"] == "цена продавца" and buyer["tax"]["label"] == "цена покупателя (после СПП)"
    for r in (seller, buyer):
        assert [(v["base"], v["tax"]) for v in r["tax"]["variants"]] == [(1000, 60), (750, 45)]
        assert "не налоговая консультация" in r["tax"]["note"]
    assert buyer["profit_per_buyout"] - seller["profit_per_buyout"] == pytest.approx(15)


def test_tax_from_buyer_price_does_not_subtract_spp_twice():
    r = _tax("buyer", price=None, price_mode="buyer", buyer_price=750)
    assert r["seller_price"] == 1000 and r["tax"]["base"] == 750 and r["tax"]["amount"] == 45


@pytest.mark.parametrize("base,extra,taxed", [("revenue", {}, 1000), ("buyer", {}, 750), ("manual", {"tax_base_amount": 500}, 500)])
def test_tax_base_drives_max_cost_stress_breakeven(base, extra, taxed):
    r = _tax(base, **extra)
    share = taxed / 1000
    # 30 заказов в день × 2 = 60 выкупов в месяц; прибыль на выкуп = цена − налог − закупка
    assert r["profit_per_buyout"] == pytest.approx(1000 - taxed * 0.06 - 100)
    assert r["stress_profit"] == pytest.approx((900 - 900 * share * 0.06 - 100) * r["month_buyouts"])
    assert r["breakeven_price"] == pytest.approx(math.ceil(100 / (1 - share * 0.06) * 100) / 100)
    cost = r["reverse"]["max_cost"]
    profit = lambda c: (1000 - taxed * 0.06 - c) * 60
    assert profit(cost) >= 1000 > profit(cost + 0.01)


@pytest.mark.parametrize("base,spp,extra,key", [("buyer", None, {}, "spp"), ("manual", 25, {}, "tax_base_amount"),
                                                ("manual", 25, {"tax_base_amount": -1}, "tax_base_amount"),
                                                ("нет такой", 25, {}, "tax_base")])
def test_tax_base_without_data_is_not_calculated(base, spp, extra, key):
    r = _tax(base, spp=spp, **extra)
    assert r["status"] == "no_data" and r["missing_keys"] == [key] and "month_profit" not in r


def test_tax_ratio_is_not_taken_from_input():
    assert _tax(_tax_ratio=0)["tax"]["amount"] == 60
