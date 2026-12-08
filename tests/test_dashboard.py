"""Сводка: ряды по дням, сравнение с прошлым периодом, оценка прибыли, структура выручки."""
from datetime import date

from app.dashboard import build, revenue_structure

TODAY = date(2026, 12, 8)


def _sale(nm, day, orders_sum, qty=1, sold=1, returns=0):
    return {"nm_id": nm, "day": day, "orders_qty": qty, "orders_sum": orders_sum,
            "sales_qty": sold, "sales_sum": orders_sum * sold / max(qty, 1), "returns_qty": returns}


def test_periods_and_deltas():
    sales = [_sale(1, "2026-12-08", 1000), _sale(1, "2026-12-02", 600),   # текущие 7 дней: 02–08
             _sale(1, "2026-12-01", 800), _sale(1, "2026-11-25", 400)]    # прошлые: 25.11–01.12
    ads = [{"nm_id": 1, "day": "2026-12-08", "spend": 160}, {"nm_id": 1, "day": "2026-12-01", "spend": 120}]
    r = build(sales, ads, {1: 300.0}, 7, TODAY, "2026-11-01")
    assert (r["from"], r["to"]) == ("2026-12-02", "2026-12-08") and len(r["current"]) == 7
    assert r["totals"]["orders_sum"] == 1600 and r["prev_totals"]["orders_sum"] == 1200
    assert r["delta"]["orders_sum"] == 33.3
    assert r["totals"]["drr"] == 10.0 and r["delta"]["drr"] == 0.0
    assert r["totals"]["profit"] == 2 * 300 - 160  # выкупы × маржа − реклама
    assert r["profit_coverage_pct"] == 100


def test_unknown_margin_and_ad_history():
    sales = [_sale(1, "2026-12-08", 1000), _sale(2, "2026-12-08", 1000)]
    r = build(sales, [], {1: 100.0, 2: None}, 7, TODAY, "2026-12-05")
    assert r["totals"]["profit"] == 100 and r["profit_coverage_pct"] == 50
    assert r["prev_totals"]["ad_spend"] is None and r["delta"]["ad_spend"] is None  # реклама тогда неизвестна
    assert r["current"][0]["ads_known"] is False and r["current"][-1]["ads_known"] is True


def test_revenue_structure_sums_to_revenue():
    t = {"revenue": 1000, "cogs": 300, "wb_fee": 250, "logistics": 100, "rebill": 0, "ads": 100,
         "storage": 20, "acceptance": 0, "penalty": 0, "deduction": 30}
    s = revenue_structure(t, {"storage": 10})
    rows = {r["key"]: r for r in s["rows"]}
    assert rows["other"]["value"] == 30 and rows["profit"]["value"] == 190 and rows["profit"]["pct"] == 19.0
    assert round(sum(r["value"] for r in s["rows"]), 2) == 1000


def test_short_sales_history_gives_no_comparison():
    sales = [_sale(1, "2026-12-08", 1000), _sale(1, "2026-12-01", 800)]
    r = build(sales, [], {}, 7, TODAY, None, sales_history_from="2026-11-28")
    assert r["prev_totals"]["orders_sum"] is None and r["delta"]["orders_sum"] is None
    assert r["previous"][0]["orders_sum"] is None and r["previous"][-1]["orders_sum"] == 800


def test_profit_by_day_uses_cost_of_that_day():
    sales = [_sale(1, "2026-12-02", 1000), _sale(1, "2026-12-08", 1000)]
    margin = lambda day: 300.0 if day < "2026-12-05" else 210.0  # себестоимость выросла на 90 ₽ с 05.12
    r = build(sales, [], {1: margin}, 7, TODAY, None)
    assert r["current"][0]["profit"] == 300 and r["current"][-1]["profit"] == 210


def test_spp_by_subject_and_alerts():
    from app.dashboard import spp_alerts, spp_by_subject
    s = lambda subj, day, price, paid: {"nm_id": 1, "day": day, "subject": subj, "orders_qty": 1, "orders_sum": price, "buyer_sum": paid}
    sales = [s("Свечи", "2026-12-08", 1000, 800), s("Свечи", "2026-12-01", 1000, 750),
             s("Коробки", "2026-12-08", 500, 400), s("Коробки", "2026-12-01", 500, 400)]
    cur = ["2026-12-0%d" % i for i in range(2, 9)]
    rows = {r["subject"]: r for r in spp_by_subject(sales, cur, ["2026-11-25", "2026-11-26", "2026-11-27", "2026-11-28", "2026-11-29", "2026-11-30", "2026-12-01"])}
    assert rows["Свечи"]["spp"] == 20.0 and rows["Свечи"]["spp_prev"] == 25.0 and rows["Свечи"]["delta"] == -5.0
    assert rows["Коробки"]["delta"] == 0.0 and rows["Свечи"]["series"][-1] == 20.0
    alerts = spp_alerts(list(rows.values()))
    assert len(alerts) == 1 and "Свечи" in alerts[0] and "упала на 5" in alerts[0]
