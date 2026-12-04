from app import parsing
from app.clusters import DEFAULT_CONFIG, Cluster, evaluate, metric, validate
from app.engine import Economics, Rule, allowed_cpo


def test_metrics():
    c = Cluster("свечи", views=1000, clicks=20, atbs=4, orders=2, spend=300)
    assert metric(c, "ctr") == 2.0 and metric(c, "cpc") == 15.0
    assert metric(c, "order_cost") == 150.0 and metric(c, "click_to_order") == 10.0
    assert metric(Cluster("x"), "ctr") is None  # нет показов — CTR не определён


def test_ctr_rule():
    cfg = validate(DEFAULT_CONFIG)  # показы от 500 и CTR до 1 %
    assert evaluate(Cluster("а", views=800, clicks=5, spend=90), cfg)
    assert evaluate(Cluster("б", views=800, clicks=20, spend=90), cfg) is None  # CTR 2,5 %
    assert evaluate(Cluster("в", views=300, clicks=0, spend=40), cfg) is None    # мало показов
    assert evaluate(Cluster("г", views=500, clicks=5, spend=40), cfg)            # границы включаются


def test_spend_without_orders():
    cfg = validate({"rules": [], "no_order_spend_factor": 2})
    assert evaluate(Cluster("а", views=100, clicks=30, spend=250), cfg, allowed_cpo=120)
    assert evaluate(Cluster("б", views=100, clicks=30, spend=200), cfg, allowed_cpo=120) is None
    assert evaluate(Cluster("в", views=100, clicks=30, orders=1, spend=900), cfg, allowed_cpo=120) is None
    assert evaluate(Cluster("г", views=100, clicks=30, spend=900), cfg, allowed_cpo=None) is None


def test_words_and_keep():
    cfg = validate({"rules": [{"words_any": ["детей"]}], "keep_words": ["картоновна"]})
    assert "детей" in evaluate(Cluster("свечи для детей"), cfg)
    assert evaluate(Cluster("свечи для дома"), cfg) is None
    assert evaluate(Cluster("свечка Картоновна для детей"), cfg) is None  # защищённое слово


def test_disabled_and_empty_rule():
    assert evaluate(Cluster("а", views=9000), validate({"enabled": False, **{"rules": DEFAULT_CONFIG["rules"]}})) is None
    assert validate({"rules": [{"conditions": [], "words_any": []}]})["rules"] == []


def test_validate_rejects_garbage():
    for bad in ({"rules": [{"conditions": [{"metric": "nope", "min": 1}]}]},
                {"rules": [{"conditions": [{"metric": "ctr"}]}]},
                {"no_order_spend_factor": -1}):
        try:
            validate(bad)
        except ValueError:
            continue
        raise AssertionError(bad)


def test_allowed_cpo():
    assert allowed_cpo(Rule(), Economics(buyout_pct=50), aov=2000) == 100.0   # 2000 * 0.5 * 10 %
    assert allowed_cpo(Rule(mode="profit"), Economics(margin=400), aov=None) == 120.0
    assert allowed_cpo(Rule(), Economics(), aov=None) is None


def test_parsing_clusters():
    payload = [{"stats": [{"advert_id": 1, "nm_id": 10, "stats": [
        {"norm_query": "свечи", "views": 1000, "clicks": 20, "atbs": 3, "orders": 1, "cpm": 300, "avg_pos": 4.5},
        {"norm_query": "", "views": 5}]}]}]
    rows = parsing.cluster_stats(payload)
    assert len(rows) == 1 and rows[0]["spend"] == 300.0 and rows[0]["norm_query"] == "свечи"

    minus = {"items": [{"advert_id": 1, "nm_id": 10, "norm_queries": ["а", "б"]}]}
    assert parsing.minus_phrases(minus, 1, 10) == ["а", "б"]
    assert parsing.minus_phrases(minus, 1, 11) is None      # товара нет в ответе — не трогаем
    assert parsing.minus_phrases({"oops": 1}, 1, 10) is None
