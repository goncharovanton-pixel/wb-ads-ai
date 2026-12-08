from app import supply_requests as sr

TARIFFS = [
    {"warehouse": "Коледино", "geo": "Центральный федеральный округ", "delivery_base": 46, "delivery_liter": 14},
    {"warehouse": "Тула", "geo": "Центральный федеральный округ", "delivery_base": 40, "delivery_liter": 12},
    {"warehouse": "Электросталь", "geo": "Центральный федеральный округ", "delivery_base": 50},
    {"warehouse": "Казань", "geo": "Приволжский федеральный округ", "delivery_base": 42},
    {"warehouse": "Без тарифа", "geo": "Приволжский федеральный округ", "delivery_base": None},
]


def _plan(*products):
    return {"products": list(products)}


def test_requests_by_okrug_with_cheapest_warehouse():
    plan = _plan(
        {"nm_id": 1, "article": "кружка", "per_day": 3, "stock_wb": 0, "ship_to_wb": 60,
         "split": [{"okrug": "Центральный федеральный округ", "share": 60, "index": 1.3, "ship": 36},
                   {"okrug": "Приволжский федеральный округ", "share": 30, "index": 0.9, "ship": 18},
                   {"okrug": "Прочие округа", "share": 10, "index": None, "ship": 6}]},
        {"nm_id": 2, "article": "шапка", "per_day": 1, "ship_to_wb": 30,
         "split": [{"okrug": "Центральный федеральный округ", "share": 100, "ship": 30}]},
        {"nm_id": 3, "article": "медленный", "per_day": 0.1, "ship_to_wb": 5,
         "split": [{"okrug": "Центральный федеральный округ", "share": 100, "ship": 5}]})
    ful = [{"nm_id": 1, "verdict": "на склад WB", "saving_month": 1200}, {"nm_id": 2, "verdict": "без разницы"},
           {"nm_id": 3, "verdict": "свой склад"}]
    reqs = sr.propose(plan, ful, TARIFFS)
    assert [r["okrug"] for r in reqs] == ["Центральный федеральный округ", "Приволжский федеральный округ"]
    c, v = reqs
    assert c["warehouse"] == "Тула" and [a["warehouse"] for a in c["alternatives"]] == ["Коледино", "Электросталь"]
    assert {i["nm_id"]: i["qty"] for i in c["items"]} == {1: 42, 2: 30}  # «прочие» — в главный округ товара
    assert v["warehouse"] == "Казань" and v["qty"] == 18
    assert "1200 ₽" in c["items"][0]["why"] and "1,3 раза" in c["items"][0]["why"]
    assert all(i["nm_id"] != 3 for r in reqs for i in r["items"])  # «свой склад» не везём


def test_small_request_merged_into_biggest():
    plan = _plan({"nm_id": 1, "per_day": 2, "ship_to_wb": 40,
                  "split": [{"okrug": "Центральный федеральный округ", "share": 85, "ship": 34},
                            {"okrug": "Приволжский федеральный округ", "share": 15, "ship": 6}]})
    reqs = sr.propose(plan, [], TARIFFS)
    assert len(reqs) == 1 and reqs[0]["qty"] == 40 and len(reqs[0]["items"]) == 1


def test_rounding_difference_goes_to_main_okrug():
    plan = _plan({"nm_id": 1, "per_day": 2, "ship_to_wb": 31,
                  "split": [{"okrug": "Центральный федеральный округ", "share": 50, "ship": 15},
                            {"okrug": "Приволжский федеральный округ", "share": 50, "ship": 15}]})
    reqs = sr.propose(plan, [], TARIFFS)
    assert sum(r["qty"] for r in reqs) == 31


def test_no_tariffs_no_warehouse():
    plan = _plan({"nm_id": 1, "per_day": 2, "ship_to_wb": 20,
                  "split": [{"okrug": "Дальневосточный федеральный округ", "share": 100, "ship": 20}]})
    r = sr.propose(plan, [], TARIFFS)[0]
    assert r["warehouse"] is None and "выберите в кабинете" in r["reason"]


def test_draft_items_sizes_and_missing():
    rows, missing, warnings = sr.draft_items(
        [{"nm_id": 1, "article": "шапка", "qty": 5}, {"nm_id": 2, "article": "кружка", "qty": 3},
         {"nm_id": 3, "article": "нет", "qty": 2}, {"nm_id": 4, "qty": 0}],
        {1: [{"sku": "a"}, {"sku": "b"}], 2: [{"sku": "c"}]})
    assert rows == [{"sku": "a", "quantity": 3}, {"sku": "b", "quantity": 2}, {"sku": "c", "quantity": 3}]
    assert len(missing) == 1 and "нет" in missing[0]
    assert len(warnings) == 1 and "2 размеров" in warnings[0]


def test_parse_barcodes():
    assert sr.parse_barcodes('[{"sku": "1", "size": "M"}, {"size": "L"}]') == [{"sku": "1", "size": "M"}]
    assert sr.parse_barcodes("не json") == [] and sr.parse_barcodes(None) == []
