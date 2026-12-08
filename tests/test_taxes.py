"""Налоги: УСН «Доходы», УСН «Доходы минус расходы», ОСНО, НДС и история ставок."""
from app import finance, taxes
from app.economics import unit_economics

USN6 = {"valid_from": "2026-01-01", "mode": "usn6", "rate": 6.0, "vat_rate": 0.0, "base": "revenue"}


def test_turnover_usn6_and_vat():
    assert taxes.turnover(USN6, 1000, 800) == (60.0, 0.0)
    assert taxes.turnover({**USN6, "base": "for_pay"}, 1000, 800) == (48.0, 0.0)
    t, v = taxes.turnover({**USN6, "vat_rate": 5.0}, 1050, 800)  # УСН с НДС 5 %: доход без НДС
    assert round(v, 2) == 50.0 and round(t, 2) == 60.0
    assert taxes.turnover({**USN6, "mode": "osno", "rate": 25.0, "vat_rate": 22.0}, 1220, 900) == (0.0, 220.0)
    assert taxes.turnover(None, 1000, 800) == (0.0, 0.0)


def test_profit_taxes():
    usn15 = {**USN6, "mode": "usn15", "rate": 15.0}
    assert taxes.on_profit(usn15, 1000, 10000) == 150
    assert taxes.on_profit(usn15, 50, 10000) == 100  # минимальный налог 1 % доходов
    assert taxes.on_profit({**USN6, "mode": "osno", "rate": 25.0}, -500, 10000) == 0
    assert taxes.on_profit(USN6, 1000, 10000) == 0


def test_tax_book_history():
    b = taxes.TaxBook([USN6, {**USN6, "valid_from": "2027-01-01", "vat_rate": 5.0}])
    assert b.at("2025-12-31") is None and b.at("2026-06-01")["vat_rate"] == 0 and b.at("2027-02-01")["vat_rate"] == 5


def _day(day, qty):
    return {"nm_id": 1, "day": day, "article": "a", "sales_qty": qty, "returns_qty": 0, "retail": 1000.0 * qty,
            "for_pay": 800.0 * qty, **{k: 0.0 for k in finance.EXPENSE_FIELDS}, "commission_pct_sum": 0.0, "commission_pct_n": 0}


def test_profit_report_with_taxes():
    book = taxes.TaxBook([USN6])
    r = finance.profit_report([_day("2026-12-01", 10)], {1: 300.0}, {1: 500.0}, tax_book=book)
    p, t = r["products"][0], r["totals"]
    assert p["tax"] == 600 and p["profit"] == 8000 - 3000 - 500 - 600
    assert t["tax"] == 600 and t["profit"] == 3900 and t["tax_label"].startswith("УСН «Доходы» 6")
    usn15 = taxes.TaxBook([{**USN6, "mode": "usn15", "rate": 15.0}])
    t2 = finance.profit_report([_day("2026-12-01", 10)], {1: 300.0}, {1: 500.0}, tax_book=usn15)["totals"]
    assert t2["tax_profit"] == 675 and t2["profit"] == 4500 - 675  # 15 % с 4 500


def test_unit_margin_includes_turnover_tax():
    row = {"net_qty": 10, "revenue": 10000.0, "for_pay": 8000.0, "logistics": 900.0, "rebill": 0.0,
           "storage": 100.0, "acceptance": 0.0, "penalty": 0.0}
    e = unit_economics(row, 400.0, 30, USN6)
    assert e["tax_unit"] == 60 and e["margin_unit"] == 240 and e["breakeven_drr"] == 24.0


def test_ausn_and_vat_rules():
    ausn8 = {**USN6, "mode": "ausn8", "rate": 8.0}
    assert taxes.turnover(ausn8, 1000, 800) == (80.0, 0.0)
    ausn20 = {**USN6, "mode": "ausn20", "rate": 20.0}
    assert taxes.on_profit(ausn20, 1000, 10000) == 300  # 3 % доходов больше 20 % прибыли
    assert taxes.on_profit(ausn20, 5000, 10000) == 1000
    assert taxes.check({**ausn8, "vat_rate": 5}) and taxes.check({**USN6, "vat_rate": 13})
    assert taxes.check({**USN6, "vat_rate": 5}) is None
    t, v = taxes.turnover({**USN6, "vat_rate": 22.0}, 1220, 1000)
    assert round(v, 2) == 220 and round(t, 2) == 60  # УСН с дохода без НДС


def test_tax_load_in_totals():
    t = finance.profit_report([_day("2026-12-01", 10)], {1: 300.0}, {}, tax_book=taxes.TaxBook([USN6]))["totals"]
    assert t["tax_turnover"] == t["tax"] and t["tax_pct_revenue"] == 6.0
    assert t["tax_pct_profit"] == round(t["tax"] / t["profit_before_tax"] * 100, 1)
