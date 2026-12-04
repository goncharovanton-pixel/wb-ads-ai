from datetime import date

from app import parsing
from app.sales import build_digest

TODAY = date(2026, 12, 4)


def day(nm, d, **kw):
    base = {"nm_id": nm, "day": d, "article": "a%d" % nm, "orders_qty": 0, "orders_sum": 0.0,
            "cancels": 0, "sales_qty": 0, "sales_sum": 0.0, "returns_qty": 0}
    return {**base, **kw}


def test_digest_weeks_and_stock():
    days = ([day(1, "2026-12-0%d" % i, orders_qty=2, orders_sum=2000) for i in (1, 2, 3)]      # эта неделя
            + [day(1, "2026-11-2%d" % i, orders_qty=4, orders_sum=4000) for i in (1, 2, 3, 4, 5)]  # прошлая
            + [day(1, "2026-12-04", orders_qty=1, orders_sum=1000)])                             # сегодня
    d = build_digest(days, {1: {"quantity": 13, "in_way": 2, "article": "a1", "subject": "Свечи"}},
                     {1: {"spend": 900.0, "orders": 3, "revenue": 3000.0}}, TODAY)
    p = d["products"][0]
    assert (d["week"]["from"], d["week"]["to"]) == ("2026-11-27", "2026-12-03")
    assert (p["orders_qty_7"], p["orders_qty_prev_7"], p["orders_today"]) == (6, 20, 1)
    assert p["orders_change_pct"] == -70.0
    assert p["days_left"] == 7.0          # 13 шт. / (26 заказов за 14 дней / 14)
    assert p["ad_drr_pct"] == 30.0
    assert d["today"]["orders_qty"] == 1 and d["stock_total"] == 13
    assert any("хватит на 7" in a for a in d["alerts"]) and any("упали на 70" in a for a in d["alerts"])


def test_digest_alerts_for_ads():
    d = build_digest([], {1: {"quantity": 0, "in_way": 0, "article": None, "subject": None},
                          2: {"quantity": 50, "in_way": 0, "article": None, "subject": None}},
                     {1: {"spend": 300.0, "orders": 0, "revenue": 0.0},
                      2: {"spend": 700.0, "orders": 0, "revenue": 0.0}}, TODAY)
    text = " | ".join(d["alerts"])
    assert "арт. 1: товара нет на складах" in text and "арт. 2: реклама потратила 700" in text
    assert d["products"][0]["days_left"] is None  # продаж нет — срок не считаем


def test_parsing_sales_and_stocks():
    orders = [{"date": "2026-12-01T10:00:00", "nmId": 1, "supplierArticle": "a1", "priceWithDisc": 1000, "isCancel": False},
              {"date": "2026-12-01T15:00:00", "nmId": 1, "supplierArticle": "a1", "priceWithDisc": 1200, "isCancel": True},
              {"date": "", "nmId": 1}]
    sales = [{"date": "2026-12-01T11:00:00", "nmId": 1, "saleID": "S123", "forPay": 800},
             {"date": "2026-12-02T11:00:00", "nmId": 1, "saleID": "R124", "forPay": -800}]
    rows = {r["day"]: r for r in parsing.sales_days(orders, sales)}
    assert rows["2026-12-01"]["orders_qty"] == 2 and rows["2026-12-01"]["cancels"] == 1
    assert rows["2026-12-01"]["orders_sum"] == 2200 and rows["2026-12-01"]["sales_sum"] == 800
    assert rows["2026-12-02"]["returns_qty"] == 1 and rows["2026-12-02"]["sales_qty"] == 0

    st = parsing.stocks([{"nmId": 1, "quantity": 5, "inWayToClient": 1, "supplierArticle": "a1", "subject": "Свечи"},
                         {"nmId": 1, "quantity": 7, "inWayToClient": 0}])
    assert st[1] == {"quantity": 12, "in_way": 1, "article": "a1", "subject": "Свечи"}


def test_stocks_rows_wrapped_and_alt_names():
    from app.wb_client import _rows
    assert _rows({"data": {"items": [{"nmId": 1}]}}) == [{"nmId": 1}]
    assert _rows({"data": [{"nmId": 2}]}) == [{"nmId": 2}]
    assert _rows([{"nmId": 3}]) == [{"nmId": 3}] and _rows(None) == []
    st = parsing.stocks([{"nmId": 1, "quantity": 2, "vendorCode": "v1", "subjectName": "Свечи"},
                         {"nmId": 1, "quantity": 3, "inWayToClient": 1}])
    assert st[1] == {"quantity": 5, "in_way": 1, "article": "v1", "subject": "Свечи"}
