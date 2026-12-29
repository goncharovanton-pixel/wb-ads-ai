"""Биддер по замеру XWAY: темп дневного бюджета, зоны, исключение кластеров по конверсии."""
from app import clusters as cl
from app.engine import (HOUR_WEIGHTS, Rule, Stats, idle_zone, pace, plan_share, split_zones)

R = Rule()  # шаг 15 %, потолок CPM 600


def test_plan_share_grows_through_the_day():
    assert plan_share(0) == 0.0
    shares = [plan_share(h) for h in range(24)]
    assert shares == sorted(shares)
    assert 0.99 < plan_share(23, 59) <= 1.0
    assert abs(plan_share(12) - sum(HOUR_WEIGHTS[:12]) / sum(HOUR_WEIGHTS)) < 1e-9


def test_pace_raises_when_spend_lags_plan():
    r = pace("cpm", 100, 90, R, budget=1000, spent_today=100, share=0.5)  # план 500
    assert r.new_bid == 115 and "отстаёт" in r.reason


def test_pace_lowers_when_spend_is_ahead():
    r = pace("cpm", 100, 90, R, budget=1000, spent_today=700, share=0.5)
    assert r.new_bid == 90 and "обгоняет" in r.reason  # 15 % вниз, но не ниже минимума


def test_pace_small_deviation_small_step():
    r = pace("cpm", 200, 90, R, budget=1000, spent_today=400, share=0.5)  # 80 % плана
    assert r.new_bid == 220  # шаг = отставание / 2 = 10 %, а не полные 15 %


def test_pace_holds_inside_corridor():
    assert pace("cpm", 100, 90, R, 1000, 500, 0.5).new_bid is None
    assert pace("cpm", 100, 90, R, 1000, 540, 0.5).new_bid is None


def test_pace_respects_economic_ceiling():
    r = pace("cpm", 140, 90, R, 1000, 100, 0.5, ceiling=150)
    assert r.new_bid == 150  # хотели +15 %, но экономика разрешает только до 150
    r = pace("cpm", 150, 90, R, 1000, 100, 0.5, ceiling=150)
    assert r.new_bid is None and "потолке" in r.reason
    r = pace("cpm", 200, 90, R, 1000, 500, 0.5, ceiling=150)
    assert r.new_bid == 150  # ставка выше потолка — опускаем


def test_pace_budget_spent_goes_to_floor():
    r = pace("cpm", 140, 90, R, 1000, 1000, 0.7)
    assert r.new_bid == 90 and "исчерпан" in r.reason
    assert pace("cpm", 90, 90, R, 1000, 1200, 0.7).new_bid is None


def test_pace_night_start_waits():
    assert pace("cpm", 100, 90, R, 1000, 0, plan_share(0, 10)).new_bid is None


def test_pace_cpc_rounds_to_kopecks():
    r = pace("cpc", 10.0, 5.0, R, 1000, 0, 0.5)
    assert r.new_bid == 11.5


def test_split_zones_search_from_clusters():
    total = Stats(views=1000, clicks=100, orders=10, spend=500, revenue=10000)
    z = split_zones(total, Stats(views=300, clicks=40, orders=8, spend=200), ["search", "recommendations"])
    assert (z["search"].views, z["search"].orders, z["search"].revenue) == (300, 8, 8000)
    rec = z["recommendations"]
    assert (rec.views, rec.clicks, rec.orders, rec.spend, rec.revenue) == (700, 60, 2, 300, 2000)


def test_split_zones_clamps_and_unknown():
    total = Stats(100, 10, 1, 50, 1000)
    z = split_zones(total, Stats(150, 20, 3, 80), ["search", "recommendations"])
    assert z["recommendations"].views == 0 and z["recommendations"].orders == 0
    assert split_zones(total, None, ["search", "recommendations"]) == {}
    assert split_zones(total, None, ["combined"]) == {"combined": total}
    assert split_zones(total, None, ["search"]) == {"search": total}


def test_idle_zone():
    assert idle_zone(Stats(clicks=40, orders=0), other_zones_orders=3, rule=R)
    assert not idle_zone(Stats(clicks=40, orders=0), other_zones_orders=0, rule=R)  # нигде не покупают
    assert not idle_zone(Stats(clicks=10, orders=0), other_zones_orders=3, rule=R)  # мало данных
    assert not idle_zone(Stats(clicks=40, orders=1), other_zones_orders=3, rule=R)


def test_cluster_relative_conversion():
    c = cl.validate(cl.DEFAULT_CONFIG)
    low = cl.evaluate(cl.Cluster("свеча", 1000, 100, 3, 1, 50), c, None, avg_cr=0.05)
    assert low and "в 5 раз ниже средней" in low
    assert cl.evaluate(cl.Cluster("свеча", 1000, 100, 3, 2, 50), c, None, avg_cr=0.05) is None
    assert cl.evaluate(cl.Cluster("свеча", 1000, 20, 3, 0, 50), c, None, avg_cr=0.05) is None  # мало кликов
    assert "ни одного заказа" in cl.evaluate(cl.Cluster("свеча", 1000, 40, 3, 0, 50), c, None, avg_cr=0.05)
    off = cl.validate({**cl.DEFAULT_CONFIG, "relative_cr_factor": 0})
    assert cl.evaluate(cl.Cluster("свеча", 1000, 100, 3, 1, 50), off, None, avg_cr=0.05) is None


def test_cluster_config_relative_validation():
    import pytest
    for bad in ({"relative_cr_factor": 0.5}, {"relative_cr_factor": -1}, {"relative_min_clicks": 0}):
        with pytest.raises(ValueError):
            cl.validate(bad)
    assert cl.validate({})["relative_cr_factor"] == 3.0  # старые конфигурации получают значение по умолчанию


def test_pace_conflict_min_over_cap_does_not_raise():
    from app import engine as eng
    r = eng.pace("cpm", 400, 700, eng.Rule(max_cpm=600), 1500, 50, 0.7)
    assert r.new_bid is None and "выше вашего потолка" in r.reason


def test_economy_decrease_wins_over_budget_pace():
    from app import engine as eng
    st = eng.Stats(views=5000, clicks=60, orders=0)
    rule = eng.Rule(max_cpm=600)
    econ = eng.decide("cpm", 400, 100, st, rule, eng.Economics(margin=-50))
    assert econ.new_bid == 340
