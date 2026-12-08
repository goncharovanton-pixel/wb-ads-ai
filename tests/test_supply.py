"""План поставок: потребность, отгрузка на WB с разбивкой по округам, где товар продаётся лучше."""
from app.supply import plan


def _r(nm, okrug, qty):
    return {"nm_id": nm, "day": "2026-12-01", "okrug": okrug, "region": "", "orders_qty": qty}


def test_need_ship_and_lack():
    regions = [_r(1, "ЦФО", 30), _r(1, "ПФО", 24), _r(1, "СФО", 6), _r(2, "ЦФО", 60)]
    stocks = {1: {"quantity": 50, "wb_quantity": 10, "mp_quantity": 40}, 2: {"quantity": 100, "wb_quantity": 100, "mp_quantity": 0}}
    p = {r["nm_id"]: r for r in plan(regions, stocks, {}, cover_days=30)["products"]}
    a = p[1]
    assert a["per_day"] == 2 and a["need"] == 60 and a["lack"] == 10 and a["days_left"] == 25
    assert a["ship_to_wb"] == 40  # нужно 60 − 10 на WB = 50, но на своём складе только 40
    split = {s["okrug"]: s for s in a["split"]}
    assert split["ЦФО"]["ship"] == 20 and split["ПФО"]["ship"] == 16 and split["СФО"]["ship"] == 4
    # магазин: ЦФО 90 из 120 (75 %), ПФО 20 %; товар 1 в ПФО — 40 %: индекс 2, продаётся там лучше
    assert split["ПФО"]["index"] == 2.0 and [b["okrug"] for b in a["best_okrugs"]] == ["ПФО", "СФО"]
    assert p[2]["ship_to_wb"] == 0 and p[2]["lack"] == 0


def test_small_okrugs_go_to_other_and_unknown_wb_stock():
    regions = [_r(1, "ЦФО", 97), _r(1, "ДФО", 3)]
    r = plan(regions, {1: {"quantity": 0}}, {}, cover_days=30)["products"][0]
    assert [s["okrug"] for s in r["split"]] == ["ЦФО", "Прочие округа"]
    assert r["ship_to_wb"] is None and r["lack"] == 100
