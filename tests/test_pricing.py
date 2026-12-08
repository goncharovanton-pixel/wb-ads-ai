"""Цена от конкурентов: СПП, стратегии, нижняя граница по экономике."""
from app.pricing import floor_price, recommend, unit_margin

ECON = {"pay_ratio": 0.8, "wb_costs_unit": 100.0, "cost": 300.0}
USN6 = {"mode": "usn6", "rate": 6.0, "vat_rate": 0.0, "base": "revenue"}


def test_margin_and_floor():
    assert unit_margin(1000, ECON, None) == 400  # 800 − 100 − 300
    assert round(unit_margin(1000, ECON, USN6), 2) == 340
    # маржа(p) = 0,74p − 400 ≥ p × (10 % + 10 %) -> p ≥ 400 / 0,54 = 741
    assert floor_price(ECON, USN6, 10, 10) == 741
    assert floor_price({**ECON, "cost": None}, USN6, 10, 10) is None
    assert floor_price({**ECON, "pay_ratio": 0.2}, None, 10, 10) is None  # никакая цена не окупается


def test_below_min_uses_spp_to_get_seller_price():
    comps = [{"site_price": 800}, {"site_price": 880}]
    r = recommend(1100, 20, comps, {"strategy": "below_min", "offset_rub": 10, "min_margin_pct": 5}, ECON, None, 10)
    # на сайте нужно 790 ₽; при СПП 20 % цена продавца = 790 / 0,8 = 987,5
    assert r["comp_min"] == 800 and r["comp_min_seller"] == 1000 and r["price"] == 988 and r["site_price"] == 790
    assert r["our_site_price"] == 880 and r["change_pct"] == -10.2


def test_floor_stops_price_war_and_no_cost_no_cut():
    comps = [{"site_price": 500}]
    r = recommend(1100, 20, comps, {"strategy": "below_min", "offset_pct": 1, "min_margin_pct": 10}, ECON, None, 10)
    assert r["price"] == r["floor"] == 909 and "нижнюю границу" in r["reason"]  # 400 / (0,8 × 0,8 − 0,2): СПП 20 %
    r2 = recommend(1100, 20, comps, {"strategy": "below_min"}, {**ECON, "cost": None}, None, 10)
    assert r2["price"] is None and "без себестоимости" in r2["reason"]
    assert recommend(1100, 20, comps, {"strategy": "monitor"}, ECON, None, 10)["price"] is None


def test_tax_from_realization_not_lk_price():
    econ = {**ECON, "real_ratio": 0.8}  # СПП 20 %: реализация 800 при цене в ЛК 1000
    # к перечислению 800 × 0,8 = 640; налог 6 % от 800 = 48; маржа 640 − 100 − 300 − 48
    assert round(unit_margin(1000, econ, USN6), 2) == 192
