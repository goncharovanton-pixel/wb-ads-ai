import json
from datetime import date, timedelta

from app import factors, memory, parsing


def _days(n=30):
    start = date(2026, 11, 1)
    return [(start + timedelta(days=i)).isoformat() for i in range(n)]


def test_wb_stock_lift_within_product():
    days = _days(30)
    sales, snaps = [], []
    for nm, base in ((1, 10), (2, 2)):  # товары с разными продажами складываются после нормировки
        for i, d in enumerate(days):
            on_wb = i % 2 == 0
            sales.append({"nm_id": nm, "day": d, "orders_qty": base * 2 if on_wb else base, "orders_sum": 1000.0})
            snaps.append({"nm_id": nm, "day": d, "wb_stock": 5 if on_wb else 0, "mp_stock": 20})
    rep = factors.report(days, sales, [], [], snaps)
    f = next(x for x in rep["within"] if x["key"] == "wb_stock")
    assert f["lift"] == 2.0 and f["change_pct"] == 100
    assert f["products"] == 2 and f["verdict"] == "помогает"
    assert f["by_product"][1]["lift"] == 2.0


def test_out_of_stock_days_not_counted_as_no_wb():
    days = _days(10)
    sales = [{"nm_id": 1, "day": d, "orders_qty": 0 if i < 5 else 3, "orders_sum": 0.0} for i, d in enumerate(days)]
    snaps = [{"nm_id": 1, "day": d, "wb_stock": 0, "mp_stock": 0 if i < 5 else 10} for i, d in enumerate(days)]
    rep = factors.report(days, sales, [], [], snaps)
    f = next(x for x in rep["within"] if x["key"] == "wb_stock")
    assert f["lift"] is None  # дни без товара вообще не сравниваются, а дней «на WB» нет
    p = rep["products"][0]
    assert p["oos_days"] == 5 and any("не было в наличии" in fl["text"] for fl in p["flags"])
    assert p["wb_days_pct"] == 0


def test_price_split_cheaper_days():
    days = _days(20)
    sales = []
    for i, d in enumerate(days):
        cheap = i % 2 == 0
        qty = 6 if cheap else 4
        sales.append({"nm_id": 7, "day": d, "orders_qty": qty, "orders_sum": qty * (900.0 if cheap else 1000.0)})
    rep = factors.report(days, sales, [], [], [])
    f = next(x for x in rep["within"] if x["key"] == "price")
    assert f["lift"] == 1.5


def test_no_data_factor():
    rep = factors.report(_days(5), [], [], [], [])
    assert all(f["verdict"] == "нет данных" for f in rep["within"])
    assert rep["products"] == []


def test_spearman_and_across():
    assert factors.spearman([1, 2, 3, 4], [10, 20, 30, 40]) == 1.0
    assert factors.spearman([1, 2, 3, 4], [4, 3, 2, 1]) == -1.0
    assert factors.spearman([1, 1, 1], [1, 2, 3]) is None
    prod = {nm: {"orders": nm, "orders_day": nm / 10, "feedbacks": nm * 5, "position": 100 - nm}
            for nm in range(1, 9)}
    a = {x["key"]: x for x in factors.across(prod)}
    assert a["feedbacks"]["rho"] == 1.0 and a["feedbacks"]["direction"] == "лучше — больше продаж"
    assert a["position"]["rho"] == -1.0 and a["position"]["direction"] == "лучше — больше продаж"
    assert a["feedbacks"]["leaders"] == 37.5  # лидеры — четверть: товары 8 и 7 (40 и 35)
    assert a["rating_percentile"]["rho"] is None


def test_flags():
    p = {"shadowed": True, "oos_days": 0, "rating_percentile": 20, "feedbacks": 3, "orders": 5, "orders_day": 1,
         "wb_days_pct": 0, "localization": 40, "position": 150, "conv": 1.0}
    texts = [f["text"] for f in factors.flags(p, {"conv_median": 4.0})]
    assert texts[0].startswith("скрыт из каталога")
    assert any("20 %" in t for t in texts) and any("локализация 40" in t for t in texts)
    assert any("конверсия" in t for t in texts) and any("только на своём складе" in t for t in texts)


def test_compact_has_no_per_product_detail():
    days = _days(10)
    sales = [{"nm_id": 1, "day": d, "orders_qty": 1, "orders_sum": 100.0} for d in days]
    c = factors.compact(factors.report(days, sales, [], [], []))
    assert "by_product" not in c["within"][0] and c["leaders"][0]["nm_id"] == 1


def test_parse_item_rating_and_search():
    r = parsing.item_rating([{"nmId": 5, "rating": 9.1, "feedbackRating": {"current": 4.8, "percentile": 72},
                              "feedbackCount": {"current": 31}, "isShadowed": False}])
    assert r[5] == {"rating": 9.1, "feedback_rating": 4.8, "rating_percentile": 72, "feedbacks": 31, "shadowed": False}
    s = parsing.search_items([{"nmId": 5, "avgPosition": {"current": 12}, "visibility": {"current": 40},
                               "openCard": {"current": 100}, "addToCart": {"current": 9}, "orders": {"current": 3},
                               "isAdvertised": True}, {"nmId": 6, "avgPosition": {"current": 0}}])
    assert s[5]["position"] == 12 and s[5]["search_orders"] == 3 and s[5]["advertised"] is True
    assert s[6]["position"] is None


def test_parse_lessons_replaces_and_dedup():
    old = "Склады WB не влияют на заказы"
    raw = "Вот: " + json.dumps({"summary": "## Итог", "lessons": [
        {"text": "Дни с остатком на складах WB дают на 35 % больше заказов (уверенность средняя)", "nm_id": None,
         "replaces": old},
        {"text": "Уже известный вывод о цене", "nm_id": "123"}]}, ensure_ascii=False)
    summary, notes = memory.parse_lessons(raw, [old, "уже известный вывод о цене."])
    assert summary == "## Итог"
    assert len(notes) == 1 and notes[0]["kind"] == "lesson" and notes[0]["replaces"] == old


def test_parse_lessons_plain_text():
    summary, notes = memory.parse_lessons("просто текст", [])
    assert summary == "просто текст" and notes == []


def test_ads_only_within_ad_history_and_product_life():
    days = _days(20)
    # товар продаётся с 6-го дня, история рекламы — с 11-го: раньше «без рекламы» не считаем
    sales = [{"nm_id": 1, "day": d, "orders_qty": 0 if i < 5 else 2, "orders_sum": 2000.0 if i >= 5 else 0.0}
             for i, d in enumerate(days)]
    ads = [{"nm_id": 1, "day": d, "spend": 100.0 if i % 2 else 0.0, "orders": 0} for i, d in enumerate(days) if i >= 10]
    rep = factors.report(days, sales, [], ads, [])
    f = next(x for x in rep["within"] if x["key"] == "ads")
    assert f["days_a"] + f["days_b"] == 10 and f["lift"] == 1.0
    assert rep["products"][0]["orders_day"] == 2.0  # 15 дней жизни товара, а не 20
