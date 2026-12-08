"""Юнит-экономика, ДРР от себестоимости и загрузка себестоимости таблицей."""
import io

import pytest
from openpyxl import Workbook, load_workbook

from app import costs
from app.economics import target_drr, unit_economics
from app.engine import Economics, Rule, Stats, decide, product_rule

ROW = {"net_qty": 10, "revenue": 10000.0, "for_pay": 8000.0, "logistics": 900.0, "rebill": 0.0,
       "storage": 100.0, "acceptance": 0.0, "penalty": 0.0, "deduction": 5000.0}


def test_unit_economics_from_cost():
    e = unit_economics(ROW, cost=400.0, profit_share=30)
    assert e["price"] == 1000 and e["for_pay_unit"] == 800 and e["wb_costs_unit"] == 100
    assert e["margin_unit"] == 300  # 800 − 100 − 400; удержания не входят
    assert e["breakeven_drr"] == 30.0 and e["recommended_drr"] == 9.0
    assert target_drr(e, None) == (9.0, "от себестоимости")
    assert target_drr(e, 15.0) == (15.0, "задана вручную")


def test_unit_economics_needs_cost_and_sales():
    assert unit_economics(ROW, None, 30)["margin_unit"] is None
    assert unit_economics({**ROW, "net_qty": 2}, 400, 30)["price"] is None
    loss = unit_economics(ROW, cost=800.0, profit_share=30)
    assert loss["margin_unit"] == -100 and loss["breakeven_drr"] == 0 and "Убыточен" in loss["reason"]


def test_product_rule_priority():
    base = Rule(mode="drr", target_drr=10)
    assert product_rule(base, None, 25.0, 300.0).mode == "drr"
    assert product_rule(base, None, 25.0, 300.0).target_drr == 25.0
    assert product_rule(base, None, None, 300.0).mode == "profit"
    assert product_rule(base, None, None, None).mode == "drr"


def test_unprofitable_product_goes_to_floor():
    r = decide("cpm", 300, 100, Stats(5000, 100, 5, 1000, 5000), Rule(mode="profit"), Economics(margin=-50))
    assert r.new_bid == 255 and "убыточен" in r.reason  # шаг 15 % к минимуму


def _xlsx(rows) -> bytes:
    wb = Workbook(); ws = wb.active
    for r in rows:
        ws.append(r)
    buf = io.BytesIO(); wb.save(buf); return buf.getvalue()


def test_template_roundtrip():
    data = costs.template([{"nm_id": 111, "article": "a-1", "cost_price": 50.0},
                           {"nm_id": 222, "article": "b-2", "cost_price": None}])
    ws = load_workbook(io.BytesIO(data)).active
    assert [c.value for c in ws[1]] == [costs.HEAD_NM, costs.HEAD_ART, costs.HEAD_COST, costs.HEAD_FROM]
    assert ws["A2"].value == 111 and ws["C2"].value == 50
    ws["C3"].value = 75
    buf = io.BytesIO(); ws.parent.save(buf)
    assert costs.parse(buf.getvalue(), "f.xlsx", {})["costs"] == {111: 50.0, 222: 75.0}


def test_parse_by_seller_article_and_errors():
    data = _xlsx([["Мой список"], ["Артикул продавца", "Себестоимость, руб"],
                  ["A-1", "120,50"], ["нет-такого", 10], ["B-2", "abc"], ["C-3", None], ["D-4", -5]])
    r = costs.parse(data, "x.xlsx", {"a-1": 1, "b-2": 2, "c-3": 3, "d-4": 4})
    assert r["costs"] == {1: 120.5} and r["skipped"] == 1 and len(r["errors"]) == 3


def test_parse_csv_semicolon():
    data = "Артикул WB;Себестоимость единицы, ₽\n111;1 200\n222;\n".encode("utf-8-sig")
    assert costs.parse(data, "c.csv", {})["costs"] == {111: 1200.0}


def test_parse_without_cost_column():
    with pytest.raises(ValueError):
        costs.parse(_xlsx([["Артикул WB", "Цена"], [1, 2]]), "x.xlsx", {})


def test_sqlite_backup_rotation(tmp_path):
    import sqlite3
    from app import backup
    db = tmp_path / "w.db"
    con = sqlite3.connect(db); con.execute("create table t(x)"); con.execute("insert into t values (1)"); con.commit(); con.close()
    folder = tmp_path / "b"
    for i in range(4):
        (folder).mkdir(exist_ok=True); (folder / f"wbads-2026-01-0{i + 1}_0000.db").write_bytes(b"")
    made = backup.make_backup(db, folder, keep=3)
    assert sqlite3.connect(made).execute("select x from t").fetchone() == (1,)
    assert len(list(folder.glob("wbads-*.db"))) == 3 and made.exists()
    assert backup.sqlite_path("sqlite+aiosqlite:///./wbads.db").name == "wbads.db"
    assert backup.sqlite_path("postgresql+asyncpg://u@h/db") is None


def test_parse_cost_history_rows():
    from datetime import datetime
    data = _xlsx([["Артикул WB", "Себестоимость единицы, ₽", "Действует с (ДД.ММ.ГГГГ)"],
                  [111, 160, "01.11.2026"], [111, 250, datetime(2026, 12, 1)], [222, 90, None], [333, 10, "вчера"]])
    r = costs.parse(data, "h.xlsx", {})
    assert r["entries"] == [{"nm_id": 111, "cost": 160.0, "valid_from": "2026-11-01"},
                            {"nm_id": 111, "cost": 250.0, "valid_from": "2026-12-01"},
                            {"nm_id": 222, "cost": 90.0, "valid_from": None}]
    assert len(r["errors"]) == 1 and "дата" in r["errors"][0]


def test_cost_book_uses_price_of_that_day():
    from app.cost_history import CostBook
    b = CostBook([(1, "2026-11-01", 160.0), (1, "2026-12-01", 250.0)])
    assert b.at(1, "2026-11-20") == 160 and b.at(1, "2026-12-01") == 250 and b.at(1, "2026-12-08") == 250
    assert b.at(1, "2026-10-15") == 160  # раньше первой записи — первая цена
    assert b.at(2, "2026-12-01") is None and 1 in b and 2 not in b


def test_profit_report_keeps_november_profit_when_cost_rises():
    from app import finance
    from app.cost_history import CostBook
    day = lambda d, q: {"nm_id": 1, "day": d, "article": "a", "sales_qty": q, "returns_qty": 0, "retail": 1000.0 * q,
                        "for_pay": 800.0 * q, **{k: 0.0 for k in finance.EXPENSE_FIELDS},
                        "commission_pct_sum": 0.0, "commission_pct_n": 0}
    rows = [day("2026-11-15", 10), day("2026-12-05", 10)]
    book = CostBook([(1, "2026-11-01", 160.0), (1, "2026-12-01", 250.0)])
    nov = finance.profit_report(rows[:1], book, {})["products"][0]
    assert nov["cogs"] == 1600 and nov["profit"] == 6400  # ноябрь — по 160 ₽, повышение его не трогает
    both = finance.profit_report(rows, book, {})["products"][0]
    assert both["cogs"] == 1600 + 2500 and both["cost_price"] == 205  # средняя за период
