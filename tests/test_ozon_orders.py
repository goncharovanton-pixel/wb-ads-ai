"""Загрузка заказов и остатков Ozon: разбор, страницы, окна истории, сбои. Ответы — вымышленные, сети нет."""
import asyncio
import json
import os
import sys

import pytest

from app import notices, ozon_client, ozon_orders as oo

sys.path.insert(0, os.path.dirname(__file__))
from test_home import scenario  # noqa: E402


def post(number="1-1", sku=11, qty=1, price="100", cur="RUB", day="2026-12-01T10:00:00Z", status="delivered", **kw):
    return {"posting_number": number, "created_at": day, "status": status,
            "products": [{"sku": sku, "offer_id": f"ART-{sku}", "name": "Свеча", "quantity": qty, "price": price, "currency_code": cur}], **kw}


def test_postings_to_days():
    obj = post("2-1", qty=2)
    obj["products"][0]["price"] = {"amount": "50.50", "currency": "rub"}
    rows, cur = oo.sales_days([post(), obj, post("3-1", day="2026-12-01T21:30:00.123456789Z")],
                              [post("4-1", qty=3, status="cancelled"), post("4-1", qty=3, status="cancelled")])
    d = {r["day"]: r for r in rows}
    assert cur == {"RUB"} and set(d) == {"2026-12-01", "2026-12-02"}  # 21:30 UTC — уже следующие сутки по Москве
    x = d["2026-12-01"]
    # 100 + 2×50,50 + 3×100: отменённые входят в заказы и считаются отдельно, повтор номера не удваивает
    assert (x["orders_qty"], x["orders_sum"], x["cancels"], x["fbs_qty"]) == (6, 501.0, 3, 3)
    assert "sales_qty" not in x  # выкупов в этих отчётах нет — и нуля мы не пишем


def test_day_falls_back_to_processing_time():
    p = post(day=None, in_process_at="2026-12-05T01:00:00+03:00")
    assert oo.sales_days([p], [])[0][0]["day"] == "2026-12-05"
    assert oo.msk_day("0001-01-01T00:00:00Z") is None


@pytest.mark.parametrize("bad", [
    {"posting_number": ""}, {"status": None}, {"products": None}, {"created_at": None}, {"created_at": "вчера"},
    {"products": [{"sku": 1, "quantity": 1}]}, {"products": [{"sku": 1, "quantity": 1, "price": "5"}]},
    {"products": [{"sku": None, "quantity": 1, "price": "5", "currency_code": "RUB"}]},
    {"products": [{"sku": 1, "quantity": 1, "price": "nan", "currency_code": "RUB"}]}])
def test_unclear_posting_is_error_not_zero(bad):
    with pytest.raises(oo.OzonFormatError):
        oo.sales_days([{**post(), **bad}], [])


def test_stocks():
    items = [{"offer_id": "A", "stocks": [{"sku": 1, "type": "fbo", "present": 10, "reserved": 3}, {"sku": 1, "type": "fbs", "present": 5, "reserved": 9}]},
             {"offer_id": "B", "stocks": []}, {"offer_id": "НЕИЗВЕСТНЫЙ", "stocks": []}]
    r = oo.stocks(items, {"B": 2})
    assert r == {1: {"article": "A", "quantity": 7, "wb_quantity": 7, "mp_quantity": 0}, 2: {"article": "B", "quantity": 0, "wb_quantity": 0, "mp_quantity": 0}}
    with pytest.raises(oo.OzonFormatError):
        oo.stocks([{"offer_id": "A", "stocks": [{"type": "fbo", "present": 1}]}], {})


def pages(monkeypatch, answers, method="postings"):
    asked = []

    async def call(self, path, body=None, method="POST"):
        asked.append(body)
        return answers[len(asked) - 1]
    monkeypatch.setattr(ozon_client.SellerAPI, "call", call)
    api = ozon_client.SellerAPI("1", "k" * 20)
    return asked, (lambda: asyncio.run(api.stocks())) if method == "stocks" else (lambda: asyncio.run(api.postings("/v3/posting/fbo/list", "a", "b")))


def test_all_pages_are_read(monkeypatch):
    asked, run = pages(monkeypatch, [{"postings": [1], "has_next": True, "cursor": "x"}, {"result": {"postings": [2], "has_next": False, "cursor": ""}}])
    assert run() == [1, 2] and [b["cursor"] for b in asked] == ["", "x"] and all(b["limit"] == 100 for b in asked)
    asked, run = pages(monkeypatch, [{"items": [1], "cursor": "x"}, {"items": [2], "cursor": "y"}, {"items": [], "cursor": "y"}], "stocks")
    assert run() == [1, 2]


@pytest.mark.parametrize("answers", [
    [{"postings": [1], "has_next": True, "cursor": ""}],                                                         # продолжение без курсора
    [{"postings": [1], "has_next": True, "cursor": "x"}, {"postings": [1], "has_next": True, "cursor": "x"}],    # курсор стоит
    [{"postings": [1]}], [{"result": []}], [{}], [[]]])
def test_incomplete_list_is_error(monkeypatch, answers):
    _, run = pages(monkeypatch, answers)
    with pytest.raises(oo.OzonFormatError):
        run()


def test_error_texts_name_ozon():
    for e, lv in (("Заказы Ozon: /v4/x: Ozon 403: no", "error"), ("Заказы Ozon: /v4/x: Ozon не ответил (ReadTimeout)", "info"),
                  ("Остатки Ozon: /v4/x: Ozon ограничил запросы", "warn"), ("Заказы Ozon: заказы в разных валютах (KZT, RUB)", "warn")):
        n = notices.from_error(e, "ozon")
        assert n["level"] == lv and "WB" not in n["text"] and n["section"] in ("Заказы Ozon", "Остатки Ozon")


FAKE = r'''
        from app import ozon_runner
        from app.models import AppSetting, SaleDay, Stock, DataDay, Product
        from sqlalchemy import select, delete, func
        from datetime import datetime, timezone
        FBO, FBS, STOCK = ozon_runner.FBO, ozon_runner.FBS, "/v4/product/info/stocks"
        END = runner.msk_now().date() - timedelta(days=1)
        log, fail, PRICE = [], {}, {"v": "1000", "c": "RUB"}
        def window(b): return b["filter"]["since"][:10], b["filter"]["to"][:10]
        async def call(self, path, body=None, method="POST"):
            log.append((path, body))
            f = fail.get(path)
            if f and f(body): raise f(body)
            if path == "/v3/product/list": return {"result": {"items": [], "total": 1}}
            if path == "/v1/seller/info": return {}
            if path == STOCK: return {"items": [{"offer_id": "OZ-1", "stocks": [{"sku": 501, "type": "fbo", "present": 12, "reserved": 2}]}], "cursor": ""}
            if path == FBS: return {"postings": [], "has_next": False, "cursor": ""}
            a, b = window(body); out = []
            for n in range(181):   # заказ в сутки, полдень по Москве
                d = (END - timedelta(days=n)).isoformat()
                if a <= d <= b:
                    out.append({"posting_number": f"P{d}", "created_at": f"{d}T09:00:00Z", "status": "cancelled" if n == 40 and PRICE.get("late") else "delivered",
                                "customer": {"name": "ИМЯ ПОКУПАТЕЛЯ"}, "products": [{"sku": 501, "offer_id": "OZ-1", "name": "Свеча", "quantity": 1, "price": {"amount": PRICE["v"], "currency": PRICE["c"]}}]})
            return {"postings": out, "has_next": False, "cursor": ""}
        ozon_client.SellerAPI.call = call
        async def add(s):
            await s.execute(delete(SaleDay).where(SaleDay.seller_id == 2)); await s.execute(delete(DataDay).where(DataDay.seller_id == 2)); await s.execute(delete(Stock).where(Stock.seller_id == 2))
            await s.execute(delete(Product).where(Product.seller_id == 2)); await s.execute(update(Seller).where(Seller.id == 2).values(last_sync=None, currency=None))
            from app.models import SourceState
            await s.execute(delete(SourceState).where(SourceState.seller_id == 2))
        do(add)
        def run(): asyncio.run(runner.run_seller(2))
        def total(): return do(lambda s: s.scalar(select(func.sum(SaleDay.orders_sum)).where(SaleDay.seller_id == 2)))
        def count(): return do(lambda s: s.scalar(select(func.count()).select_from(SaleDay).where(SaleDay.seller_id == 2)))
        def mark(): return json.loads(do(lambda s: s.get(AppSetting, "ozon_orders:2")).value)
        def oz(days=14): return next(x for x in get(f"/api/home?days={days}")["shops"] if x["id"] == 2)
'''


def test_full_load_and_repeat_without_doubles(tmp_path):
    scenario(tmp_path, FAKE + r'''
        run()
        assert count() == 180 and total() == 180000 and mark()["to"] is None
        assert "ИМЯ ПОКУПАТЕЛЯ" not in str(do(lambda s: s.get(Product, 1)).__dict__)
        h = get("/api/home?days=90"); s = h["shops"][1]["sections"]
        assert s["orders"]["state"] == "ok" and s["orders"]["value"] == 90000 and s["orders"]["delta"] == 0.0   # история хватает на сравнение 90 к 90
        assert s["buyouts"]["state"] == "unsupported" and s["buyouts"]["value"] is None                         # не ноль выкупов
        assert s["profit"]["value"] is None and s["payout"]["value"] is None and s["drr"]["value"] is None
        assert s["stock"]["qty"] == 10 and s["stock"]["value"] is None and "без цены" in s["stock"]["note"]
        assert h["total"]["sales_qty"] is None and h["total"]["orders_sum"] is not None
        d = get("/api/sellers/2/dashboard?days=14")
        assert d["totals"]["sales_qty"] is None and d["totals"]["cancels"] == 0 and d["current"][0]["sales_sum"] is None and d["products"][0]["ad_spend"] is None
        g = get("/api/sellers/2/sales"); assert g["week"]["sales_qty"] is None and g["week"]["orders_qty"] == 7 and g["ad_spend_total"] is None
        a = get("/api/summary/dashboard?days=14"); assert a["totals"]["sales_qty"] is None and a["totals"]["orders_sum"] > 14000
        # повторный проход: только свежие две недели, ничего не удвоилось; пути — действующие методы, только чтение
        log.clear(); run()
        assert count() == 180 and total() == 180000 and [p for p, _ in log].count(FBO) == 1
        assert {p for p, _ in log} <= {"/v3/product/list", FBO, FBS, STOCK}
        # через сутки история перечитывается: поздняя отмена догоняет
        PRICE["late"] = 1
        async def old(s): (await s.get(AppSetting, "ozon_orders:2")).value = json.dumps({"to": None, "done": "2020-01-01T00:00:00+00:00"})
        do(old); run()
        assert do(lambda s: s.scalar(select(func.sum(SaleDay.cancels)).where(SaleDay.seller_id == 2))) == 1 and count() == 180
    ''')


def test_failure_keeps_data_and_resumes(tmp_path):
    scenario(tmp_path, FAKE + r'''
        cut = (END - timedelta(days=70)).isoformat()
        fail[FBS] = lambda b: ozon_client.OzonNetworkError("/v4/posting/fbs/list: Ozon не ответил (ReadTimeout)") if window(b)[0] < cut else None
        run()
        got = count(); at = mark()["to"]
        assert 14 < got < 180 and at is not None and total() == got * 1000
        s = oz(); assert s["sections"]["orders"]["state"] == "ok" and s["sections"]["orders"]["value"] == 14000    # свежие дни полные
        s = oz(90); assert s["sections"]["orders"]["state"] == "partial" and "не загружено" in s["sections"]["orders"]["note"]
        assert "Ozon не ответил" in str(get("/api/notifications")) and "WB не" not in str([i for i in get("/api/notifications")["items"] if i["shop_id"] == 2])
        fail.clear(); log.clear(); run()
        assert count() == 180 and mark()["to"] is None
        assert max(window(b)[1] for p, b in log if p == FBO and window(b)[1] <= at + "~") <= (END - timedelta(days=30)).isoformat()   # продолжили с места остановки
        assert not any(i["shop_id"] == 2 and i["level"] != "info" for i in get("/api/notifications")["items"])
        # остатки отказали — заказы живы, прежние остатки на месте; и наоборот
        fail[STOCK] = lambda b: ozon_client.OzonError(STOCK + ": Ozon 403: role")
        run(); s = oz()
        assert s["sections"]["orders"]["state"] == "ok" and s["sections"]["stock"]["qty"] == 10
        fail.clear(); fail[FBO] = lambda b: ozon_client.OzonError(FBO + ": Ozon 403: role")
        run(); s = oz()
        assert s["sections"]["orders"]["value"] == 14000 and "отказал ключу" in s["sections"]["orders"]["note"] and count() == 180
        assert get("/api/connections")[1]["status"]["level"] == "error"
    ''')


def test_first_failure_is_not_zero(tmp_path):
    scenario(tmp_path, FAKE + r'''
        fail[FBO] = lambda b: ozon_client.OzonError(FBO + ": Ozon 403: role")
        run(); s = oz()["sections"]
        assert s["orders"]["state"] == "denied" and s["orders"]["value"] is None and s["stock"]["qty"] == 10 and count() == 0
        t = get("/api/home?days=14")["total"]; assert not t["complete"] and t["excluded"][0]["id"] == 2
        assert "cancel" not in str(log)
        from app import reports
        async def rep(s): return await reports.seller_day(s, await s.get(Seller, 2), END.isoformat())
        txt = do(rep); assert "не загружены" in txt and "Реклама: 0" not in txt and "/v3/" not in txt
    ''')


def test_currency_is_never_mixed(tmp_path):
    scenario(tmp_path, FAKE + r'''
        PRICE["c"] = "KZT"; run()
        h = get("/api/home?days=14"); s = h["shops"][1]
        assert s["currency"] == "KZT" and s["sections"]["orders"]["value"] == 14000 and h["total"]["orders_sum"] == 615000 and "KZT" in h["total"]["excluded"][0]["reason"]
        PRICE["c"] = "RUB"; before = total(); run()
        assert total() == before and oz()["currency"] == "KZT" and "валюта" in oz()["sections"]["orders"]["note"]
    ''')


def test_refresh_button_and_new_shop(tmp_path):
    scenario(tmp_path, FAKE + r'''
        r = c.post("/api/sellers/2/refresh", headers=O).json()
        assert r["message"] == "Заказы и остатки Ozon обновлены" and r["sales_rows"] >= 180 and count() == 180
        lock = ozon_runner._locks[2]
        class Busy:
            def locked(self): return True
        ozon_runner._locks[2] = Busy()
        assert "уже идёт" in c.post("/api/sellers/2/refresh", headers=O).json()["message"]
        ozon_runner._locks[2] = lock
        started = []
        async def first(sid): started.append(sid)
        runner.run_seller = first
        r = c.post("/api/sellers/ozon", headers=E, json={"client_id": "42", "api_key": "k" * 30}); assert r.status_code == 200, r.text
        assert started == [r.json()["id"]] and r.json()["connection"]["status"]["level"] == "loading"
        h = get("/api/home", E); assert h["shops"][0]["sections"]["orders"]["state"] == "loading" and h["total"]["orders_sum"] is None
        # удаление стирает и отметку истории: номер кабинета может достаться другому
        assert c.delete("/api/sellers/2", headers=O).status_code == 200
        assert do(lambda s: s.get(AppSetting, "ozon_orders:2")) is None and count() == 0
    ''')


def test_deleted_shop_stops_loading(tmp_path):
    scenario(tmp_path, FAKE + r'''
        def gone(b):
            async def rm():
                async with db.Session() as s: await s.execute(delete(Seller).where(Seller.id == 2)); await s.commit()
            import threading; t = threading.Thread(target=lambda: asyncio.run(rm())); t.start(); t.join()
        fail[FBS] = gone
        run()
        assert count() == 0
    ''')
