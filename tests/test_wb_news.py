from app import wb_news as w
from app.news_runner import msk_iso

BOX = {"dtNextBox": "2026-12-15", "warehouseList": [
    {"warehouseName": "Коледино", "geoName": "ЦФО", "boxDeliveryBase": "48", "boxDeliveryLiter": "11,2",
     "boxDeliveryCoefExpr": "160", "boxDeliveryMarketplaceBase": "40", "boxDeliveryMarketplaceLiter": "11",
     "boxDeliveryMarketplaceCoefExpr": "125", "boxStorageBase": "0,14", "boxStorageLiter": "0,07", "boxStorageCoefExpr": "-"}]}


def test_tariff_rows_parse_commas_and_dash():
    r = w.tariff_rows(BOX)[0]
    assert r["delivery_liter"] == 11.2 and r["storage_base"] == 0.14 and r["storage_coef"] is None and r["fbs_coef"] == 125


def test_tariff_changes_and_event():
    old = w.tariff_rows(BOX)
    new = [dict(old[0], fbs_coef=150.0)]
    ch = w.tariff_changes(old, new)
    assert ch == [{"warehouse": "Коледино", "field": "fbs_coef", "old": 125, "new": 150, "pct": 20.0}]
    ev = w.tariff_event(ch, "2026-12-15", future=True)
    assert ev["ext_id"] == "next-2026-12-15" and ev["importance"] == 2 and "изменятся с 15.12.2026" in ev["title"]
    assert "125 → 150" in ev["text"] and w.tariff_event([], "2026-12-15", True) is None


def test_commission_events_only_for_our_categories():
    rows = w.commission_rows([{"subjectID": 1, "subjectName": "Кружки", "kgvpMarketplace": 20, "paidStorageKgvp": 18},
                              {"subjectID": 2, "subjectName": "Шины", "kgvpMarketplace": 10, "paidStorageKgvp": 9}])
    old = {1: {"fbs": 18.0, "fbw": 18.0, "dbs": None}, 2: {"fbs": 5.0, "fbw": 9.0, "dbs": None}}
    ev = w.commission_events(old, rows, {"Кружки"}, "2026-12-08")
    assert len(ev) == 1 and "FBS 18 → 20 %" in ev[0]["text"] and ev[0]["importance"] == 2


def test_notice_noise_and_news():
    assert w.notice_event({"id": "u1", "title": "У вас новый заказ", "text": "..."})["importance"] == 0
    n = w.notice_event({"id": "u2", "title": "Проведён замер товара", "text": "Склад измерил товар"})
    assert "importance" not in n and n["kind"] == "notice"
    e = w.news_event({"id": 7369, "header": "Логистика", "content": "С 15.12 ...", "date": "2026-12-05T14:10:35+03:00",
                      "types": [{"id": 1, "name": "Логистика"}]})
    assert e["ext_id"] == "7369" and e["tags"] == "Логистика"


def test_measurement_penalty_event():
    m = w.measurement_row({"nmId": 5, "dimId": 9, "volume": 6.47, "length": 28, "width": 7, "height": 33,
                           "volumeSup": 4.95, "lengthSup": 33, "widthSup": 8, "heightSup": 33, "prcOver": 30.7,
                           "penaltyAmount": 449.83, "isValid": True, "dtBonus": "2026-12-01T00:00:00Z",
                           "dateStart": "2026-11-09T13:35:57Z", "dateEnd": "2026-11-29T13:35:57Z"}, "penalty")
    ev = w.measurement_event(m, "кружка-01")
    assert ev["importance"] == 3 and ev["nm_id"] == 5 and "6.47 л" in ev["facts"] and "449.83 ₽" in ev["facts"]


def test_memory_skips_noise_and_irrelevant():
    ev = [{"kind": "news", "analyzed": True, "relevant": False, "importance": 3, "date": "2026-12-01", "title": "a"},
          {"kind": "notice", "analyzed": True, "relevant": True, "importance": 0, "topic": "заказы", "date": "2026-12-02", "title": "b"},
          {"kind": "tariff", "analyzed": True, "relevant": True, "importance": 2, "date": "2026-12-03", "title": "c", "facts": "f"},
          {"kind": "news", "analyzed": False, "importance": 1, "date": "2026-12-04", "title": "d"}]
    assert [m["title"] for m in w.memory(ev)] == ["c"]


def test_msk_iso():
    assert msk_iso("2026-12-08T11:18:09.308Z") == "2026-12-08T14:18:09"
    assert msk_iso("2026-12-05T14:10:35+03:00") == "2026-12-05T14:10:35"
