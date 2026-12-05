from app import parsing
from app.engine import Economics, Rule, Stats, apply_strategy, decide

RULE = Rule()  # ДРР 10%, шаг 15%, потолок CPM 600, CPC 30, 30 кликов минимум


def test_holds_when_few_clicks():
    r = decide("cpm", 300, 150, Stats(views=500, clicks=10), RULE, Economics())
    assert r.new_bid is None and "Мало данных" in r.reason


def test_lowers_on_views_without_clicks():
    r = decide("cpm", 300, 150, Stats(views=5000, clicks=10), RULE, Economics())
    assert r.new_bid == 255  # -15%


def test_lowers_on_clicks_without_orders():
    r = decide("cpm", 300, 150, Stats(views=4000, clicks=100), RULE, Economics())
    assert r.new_bid == 255


def test_cpm_target_from_drr():
    # CTR 5%, CR 10%, чек 2000 ₽ -> выручка на 1000 показов 10 000 ₽ -> при ДРР 10% ставка 1000 ₽
    s = Stats(views=10000, clicks=500, orders=50, spend=3000, revenue=100000)
    r = decide("cpm", 300, 150, s, RULE, Economics())
    assert round(r.target) == 1000
    assert r.new_bid == 345  # но за цикл не больше +15%


def test_cap_and_floor():
    s = Stats(views=10000, clicks=500, orders=50, revenue=100000)
    assert decide("cpm", 580, 150, s, RULE, Economics()).new_bid == 600  # потолок
    weak = Stats(views=10000, clicks=100, orders=1, revenue=500)
    assert decide("cpm", 160, 150, weak, RULE, Economics()).new_bid == 150  # не ниже минимума WB


def test_buyout_halves_target():
    s = Stats(views=10000, clicks=500, orders=50, revenue=100000)
    assert round(decide("cpm", 300, 150, s, RULE, Economics(buyout_pct=50)).target) == 500


def test_cpc_profit_mode():
    # CR 10%, маржа 400 ₽, рекламе 30% -> клик стоит 12 ₽
    rule = Rule(mode="profit")
    s = Stats(views=10000, clicks=500, orders=50, revenue=100000)
    r = decide("cpc", 11, 4, s, rule, Economics(margin=400))
    assert round(r.target, 2) == 12.0 and r.new_bid == 12.0


def test_profit_mode_falls_back_without_margin():
    s = Stats(views=10000, clicks=500, orders=50, revenue=100000)
    r = decide("cpc", 10, 4, s, Rule(mode="profit"), Economics())
    assert round(r.target, 2) == 20.0 and "маржа не заполнена" in r.reason


def test_low_stock_drops_towards_floor():
    s = Stats(views=10000, clicks=500, orders=50, revenue=100000)
    r = decide("cpm", 300, 150, s, RULE, Economics(stock_days=2))
    assert r.new_bid == 255 and "Остатка" in r.reason


def test_floor_above_cap_is_flagged():
    r = decide("cpm", 300, 700, Stats(), RULE, Economics())
    assert r.new_bid is None and "выше вашего потолка" in r.reason


def test_no_change_when_close():
    s = Stats(views=10000, clicks=500, orders=50, revenue=30300)  # цель ≈ 303 ₽
    assert decide("cpm", 300, 150, s, RULE, Economics()).new_bid is None


def test_parsing():
    count = {"adverts": [
        {"status": 9, "advert_list": [{"advertId": 1}, {"advertId": 2}]},
        {"status": 7, "advert_list": [{"advertId": 3}]}]}
    assert parsing.campaign_ids(count) == [1, 2]

    adv = [{"id": 1, "status": 9, "bid_type": "manual",
            "settings": {"name": "A", "payment_type": "cpm",
                         "placements": {"search": True, "recommendations": False}},
            "nm_settings": [{"nm_id": 10, "bids_kopecks": {"search": 25000, "recommendations": 15000}}]},
           {"id": 2, "status": 9, "bid_type": "unified", "settings": {"payment_type": "cpm"},
            "nm_settings": [{"nm_id": 11, "bids_kopecks": {"search": 18000}}]}]
    rows = parsing.adverts(adv)
    assert [(r["advert_id"], r["placement"], r["bid"]) for r in rows] == [
        (1, "search", 250.0), (2, "combined", 180.0)]

    stats = [{"advertId": 1, "days": [
        {"apps": [{"nms": [{"nmId": 10, "views": 100, "clicks": 5, "orders": 1, "sum": 30, "sum_price": 900}]}]},
        {"apps": [{"nms": [{"nmId": 10, "views": 50, "clicks": 2, "orders": 0, "sum": 12, "sum_price": 0}]}]}]}]
    stats[0]["days"][1]["date"] = "2026-12-03T00:00:00Z"
    assert parsing.fullstats(stats, today="2026-12-03")[(1, 10)] == {
        "views": 150, "clicks": 7, "orders": 1, "spend": 42, "revenue": 900, "spend_today": 12}

    mins = {"bids": [{"nm_id": 10, "bids": [{"type": "search", "value": 15000},
                                             {"type": "recommendation", "value": 12000}]}]}
    assert parsing.min_bids(mins) == {(10, "search"): 150.0, (10, "recommendations"): 120.0}


def test_strategies():
    base = Rule()  # ДРР 10 %, шаг 15 %, 30 кликов, остаток 5 дней
    assert apply_strategy(base, "balance") == base and apply_strategy(base, None) == base
    launch = apply_strategy(base, "launch")
    assert (launch.target_drr, launch.min_clicks, launch.step_pct) == (15.0, 15, 22.5)
    assert apply_strategy(base, "growth").target_drr == 20.0
    assert apply_strategy(base, "hold").step_pct == 7.5
    assert apply_strategy(base, "clearance").low_stock_days == 0.0
    assert apply_strategy(Rule(target_drr=80, step_pct=40), "growth").target_drr == 100.0  # потолки
    assert base.target_drr == 10.0  # исходное правило не меняется


def test_cluster_config_garbage_is_value_error():
    """Мусор в настройках кластеров — ValueError (422), а не падение сервера (500)."""
    import pytest
    from app import clusters as cl
    for bad in ({"rules": "x"}, {"rules": ["x"]}, {"rules": [{"conditions": "x"}]},
                {"rules": [{"conditions": [{"metric": "views", "min": [1]}]}]},
                {"rules": [{"conditions": [{"metric": ["views"], "min": 1}]}]},
                {"rules": [{"conditions": [{"metric": "views", "min": "nan"}]}]},
                {"no_order_spend_factor": "abc"}, {"keep_words": "слово"}, "x"):
        with pytest.raises(ValueError):
            cl.validate(bad)
    ok = cl.validate(cl.DEFAULT_CONFIG)
    assert ok["rules"][0]["conditions"][0] == {"metric": "views", "min": 500.0, "max": None}
