from app import fulfillment as f

T = [{"warehouse": "Коледино", "delivery_base": 46, "delivery_liter": 14, "fbs_base": 60, "fbs_liter": 18,
      "storage_base": 0.08, "storage_liter": 0.08},
     {"warehouse": "Казань", "delivery_base": 40, "delivery_liter": 12, "fbs_base": 58, "fbs_liter": 17,
      "storage_base": 0.07, "storage_liter": 0.07}]
P = {"nm_id": 1, "price": 1000, "per_day": 3, "fbs_share": 80, "volume": 3}


def test_logistics_first_and_extra_liters():
    assert f.logistics(46, 14, 3) == 74 and f.logistics(46, 14, 0.5) == 46 and f.logistics(None, 1, 2) is None


def test_compare_moves_fast_seller_to_wb():
    r = f.compare(P, {"fbs": 20, "fbw": 18}, T, {"wb_cover_days": 30})
    # FBS: 200 + медиана(96, 92)=94 ; FBO: 180 + медиана(74, 64)=69 + хранение медиана(0.24,0.21)=0.225*15
    assert r["verdict"] == "на склад WB" and r["fbs_unit"] == 294 and r["fbo_unit"] == round(180 + 69 + 0.225 * 15, 2)
    assert r["saving_month"] == round((294 - r["fbo_unit"]) * 3 * 30 * 0.8)
    assert r["parts"]["best_warehouse"] == "Казань"


def test_compare_slow_or_no_data():
    assert f.compare({**P, "per_day": 0.1}, {"fbs": 20, "fbw": 18}, T, {})["verdict"] == "свой склад"
    r = f.compare({**P, "volume": None}, {"fbs": 20, "fbw": 18}, T, {})
    assert r["verdict"] == "нет данных" and "габаритов" in r["why"][0]


def test_supply_cost_can_flip_verdict():
    r = f.compare(P, {"fbs": 20, "fbw": 20}, T, {"supply_cost_liter": 15, "wb_cover_days": 60})
    assert r["verdict"] == "свой склад"
