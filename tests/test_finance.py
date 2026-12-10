from app import auth, parsing
from app.finance import abc, profit_report, report_days


def test_report_days_v1_and_v5_names():
    rows = [
        # новая версия: camelCase, суммы строками
        {"rrdId": 1, "nmId": 10, "saName": "a10", "docTypeName": "Продажа", "quantity": 1, "retailAmount": "1000",
         "forPay": "800", "deliveryRub": "0", "commissionPercent": "15", "rrDt": "2026-11-20"},
        # старая версия: snake_case
        {"rrd_id": 2, "nm_id": 10, "doc_type_name": "Продажа", "quantity": 1, "retail_amount": 1000,
         "ppvz_for_pay": 820, "commission_percent": 13, "rr_dt": "2026-11-20"},
        {"rrdId": 3, "nmId": 10, "docTypeName": "Возврат", "quantity": 1, "retailAmount": "1000", "forPay": "800",
         "rrDt": "2026-11-20"},
        {"rrdId": 4, "nmId": 10, "supplierOperName": "Логистика", "deliveryRub": "90", "rrDt": "2026-11-20"},
        {"rrdId": 5, "nmId": 0, "supplierOperName": "Хранение", "storageFee": "300", "rrDt": "2026-11-20"},
        {"rrdId": 6, "nmId": 10, "rrDt": ""},
    ]
    days = {r["nm_id"]: r for r in report_days(rows)}
    p = days[10]
    assert (p["sales_qty"], p["returns_qty"]) == (2, 1)
    assert (p["retail"], p["for_pay"], p["logistics"]) == (1000.0, 820.0, 90.0)
    assert p["commission_pct_sum"] / p["commission_pct_n"] == 14.0 and p["article"] == "a10"
    assert days[0]["storage"] == 300.0


def test_profit_report():
    days = [{"nm_id": 10, "day": "2026-11-20", "article": "a10", "sales_qty": 10, "returns_qty": 1,
             "retail": 9000.0, "for_pay": 7000.0, "logistics": 900.0, "storage": 100.0, "penalty": 0.0,
             "deduction": 0.0, "acceptance": 0.0, "commission_pct_sum": 150.0, "commission_pct_n": 10},
            {"nm_id": 20, "day": "2026-11-20", "article": "a20", "sales_qty": 2, "returns_qty": 0,
             "retail": 1000.0, "for_pay": 800.0, "logistics": 200.0, "storage": 0.0, "penalty": 0.0,
             "deduction": 0.0, "acceptance": 0.0, "commission_pct_sum": 0.0, "commission_pct_n": 0},
            {"nm_id": 0, "day": "2026-11-20", "article": None, "sales_qty": 0, "returns_qty": 0,
             "retail": 0.0, "for_pay": 0.0, "logistics": 0.0, "storage": 500.0, "penalty": 0.0,
             "deduction": 100.0, "acceptance": 0.0, "commission_pct_sum": 0.0, "commission_pct_n": 0}]
    r = profit_report(days, {10: 300.0}, {10: 1000.0, 30: 50.0})
    p = {x["nm_id"]: x for x in r["products"]}
    # 7000 − 900 − 100 − 300 × 9 − 1000 = 2300
    assert p[10]["profit"] == 2300.0 and p[10]["profit_per_unit"] == round(2300 / 9, 2)
    assert p[10]["wb_fee_pct"] == 22.2 and p[10]["commission_pct"] == 15.0 and p[10]["drr_pct"] == 11.1
    # себестоимости нет — прибыль без неё: 800 − 200 логистики = 600, товар помечен
    assert p[20]["profit"] == 600.0 and p[20]["cost_missing"] and r["missing_cost"] == [20]
    assert not p[10]["cost_missing"] and p[20]["cogs"] == 0
    assert p[30]["profit"] == -50.0                                    # реклама без продаж — убыток
    assert r["shop_costs"]["storage"] == 500.0
    assert r["totals"]["profit"] == 2300.0 + 600.0 - 50.0 - 600.0      # минус расходы магазина
    # себестоимость указали — прибыль товара пересчиталась
    r2 = profit_report(days, {10: 300.0, 20: 100.0}, {10: 1000.0, 30: 50.0})
    p2 = {x["nm_id"]: x for x in r2["products"]}
    assert p2[20]["profit"] == 400.0 and not p2[20]["cost_missing"] and r2["missing_cost"] == []
    assert (p[10]["abc_revenue"], p[20]["abc_revenue"], p[30]["abc_revenue"]) == ("A", "B", "C")


def test_abc():
    g = abc({"a": 70, "b": 20, "c": 6, "d": 4, "e": -5, "f": 0})
    assert g == {"a": "A", "b": "A", "c": "B", "d": "C", "e": "C", "f": "C"}
    assert abc({}) == {}


def test_tokens_and_passwords(monkeypatch):
    monkeypatch.setattr(auth.settings.__class__, "secret_key", "k" * 44, raising=False)
    h = auth.hash_password("secret123")
    assert auth.check_password("secret123", h) and not auth.check_password("wrong", h)
    assert not auth.check_password("x", "garbage")
    t = auth.make_token(auth.Principal(5, "ivan", "manager"), now=1000)
    p = auth.read_token(t, now=2000)
    assert (p.user_id, p.login, p.role, p.is_owner) == (5, "ivan", "manager", False)
    assert auth.read_token(t, now=1000 + auth.TOKEN_TTL + 1) is None      # просрочен
    data, sig = t.split(".")
    assert auth.read_token(data + "." + "0" * len(sig), now=2000) is None  # подделан
    assert auth.read_token("мусор") is None


def test_fullstats_window_and_ad_days():
    raw = [{"advertId": 1, "days": [
        {"date": "2026-11-01T00:00:00Z", "apps": [{"nms": [{"nmId": 10, "views": 100, "clicks": 1, "sum": 50}]}]},
        {"date": "2026-12-03T00:00:00Z", "apps": [{"nms": [{"nmId": 10, "views": 10, "clicks": 1, "sum": 5}]}]}]}]
    w = parsing.fullstats(raw, today="2026-12-03", since="2026-11-27")[(1, 10)]
    assert (w["views"], w["spend"], w["spend_today"]) == (10, 5, 5)
    d = parsing.ad_days(raw)
    assert {k: v["spend"] for k, v in d.items()} == {(10, "2026-11-01"): 50, (10, "2026-12-03"): 5}
    assert d[(10, "2026-11-01")]["views"] == 100 and d[(10, "2026-11-01")]["clicks"] == 1


def test_report_days_live_format_2026_12():
    """Формат отчёта, полученный с живого кабинета 04.12.2026: деньги строками, логистика в
    deliveryService (deliveryAmount — штуки), хранение paidStorage, дата rrDate."""
    rows = [
        {"nmId": 10, "docTypeName": "Продажа", "sellerOperName": "Продажа", "quantity": 1,
         "retailAmount": "1000.5", "forPay": "800", "commissionPercent": 20, "rrDate": "2026-11-20",
         "vendorCode": "a10", "deliveryAmount": 0, "deliveryService": "0"},
        {"nmId": 10, "docTypeName": "", "sellerOperName": "Доставка", "quantity": 0,
         "deliveryAmount": 1, "returnAmount": 0, "deliveryService": "75.5", "rrDate": "2026-11-20"},
        {"nmId": 10, "docTypeName": "", "sellerOperName": "Возмещение издержек по перемещению и операционной обработке товара",
         "quantity": 1, "rebillLogisticCost": "7.6", "rrDate": "2026-11-20"},
        {"nmId": 10, "docTypeName": "Продажа", "sellerOperName": "Добровольная компенсация при возврате",
         "quantity": 1, "forPay": "120", "rrDate": "2026-11-20"},
        {"nmId": 10, "docTypeName": "Возврат", "sellerOperName": "Возврат", "quantity": 1,
         "retailAmount": "500", "forPay": "400", "rrDate": "2026-11-20"},
        {"nmId": 0, "docTypeName": "", "sellerOperName": "Хранение", "paidStorage": "300.25", "rrDate": "2026-11-21"},
        {"nmId": 0, "docTypeName": "", "sellerOperName": "Удержание", "deduction": "50", "paidAcceptance": "10",
         "rrDate": "2026-11-21"},
    ]
    days = {r["nm_id"]: r for r in report_days(rows)}
    d = days[10]
    assert d["day"] == "2026-11-20" and d["article"] == "a10"
    assert d["sales_qty"] == 1 and d["returns_qty"] == 1      # компенсация и возмещение — не продажи
    assert d["logistics"] == 75.5                            # рубли, а не количество доставок
    assert d["rebill"] == 7.6
    assert d["retail"] == 500.5 and d["for_pay"] == 520.0     # 800 + 120 − 400
    s = days[0]
    assert s["day"] == "2026-11-21"
    assert s["storage"] == 300.25 and s["deduction"] == 50.0 and s["acceptance"] == 10.0
    r = profit_report(list(days.values()), {10: 100.0}, {})
    assert r["shop_costs"]["storage"] == 300.25 and "rebill" in r["totals"]
    p = r["products"][0]
    assert p["profit"] == round(520.0 - 75.5 - 7.6 - 0 * 100.0, 2)


def test_report_days_keys_fit_finance_table():
    """Каждое поле report_days должно быть колонкой FinanceDay, иначе синхронизация финансов падает."""
    from app.models import FinanceDay
    cols = {c.name for c in FinanceDay.__table__.columns}
    row = report_days([{"nmId": 1, "rrDate": "2026-11-20", "docTypeName": "Продажа",
                        "sellerOperName": "Продажа", "quantity": 1, "forPay": "1"}])[0]
    assert set(row) <= cols, set(row) - cols


def test_deductions_split_by_kind():
    """Удержания за рекламу с баланса и за кредит WB не вычитаются из прибыли, прочие — вычитаются."""
    from app.finance import deduction_kind, deduction_types
    rows = [
        {"nmId": 0, "rrDate": "2026-11-20", "deduction": "500", "bonusTypeName": "Оказание услуг «ВБ.Продвижение»"},
        {"nmId": 0, "rrDate": "2026-11-20", "deduction": "1000", "bonusTypeName": "Удержание в счёт погашения кредита"},
        {"nmId": 0, "rrDate": "2026-11-20", "deduction": "70", "bonusTypeName": "Платная подписка «Джем»"},
        {"nmId": 1, "rrDate": "2026-11-20", "docTypeName": "Продажа", "sellerOperName": "Продажа",
         "quantity": 1, "retailAmount": "1000", "forPay": "800"},
    ]
    days = report_days(rows)
    shop = next(d for d in days if d["nm_id"] == 0)
    assert (shop["deduction_ads"], shop["deduction_loan"], shop["deduction"]) == (500, 1000, 70)
    rep = profit_report(days, {1: 300}, {1: 100})
    assert rep["totals"]["profit"] == 800 - 300 - 100 - 70  # ни реклама с баланса, ни кредит не вычтены
    assert rep["totals"]["deduction_loan"] == 1000 and rep["totals"]["deduction_ads"] == 500
    assert deduction_kind("Займ на развитие") == "deduction_loan" and deduction_kind("Штраф") == "deduction"
    assert {t["kind"] for t in deduction_types(rows)} == {"deduction_ads", "deduction_loan", "deduction"}


def test_commission_split_spp():
    """Доля WB (продажа − к перечислению) меньше ставки: СПП WB оплачивает из своей комиссии.
    Цена после скидки продавца 1000, комиссия 32 % = 320, СПП 25 % — покупатель платит 750, нам 680."""
    rows = [{"nmId": 7, "docTypeName": "Продажа", "sellerOperName": "Продажа", "quantity": 1, "rrDate": "2026-11-20",
             "retailPriceWithDiscRub": "1000", "retailAmount": "750", "forPay": "680", "commissionPercent": 32}]
    r = profit_report(report_days(rows), {}, {})
    p, t = r["products"][0], r["totals"]
    assert p["wb_fee"] == 70 and p["wb_fee_pct"] == 9.3
    assert p["commission_rub"] == 320 and p["commission_rate_pct"] == 32
    assert p["spp_rub"] == 250 and p["spp_pct"] == 25 and p["wb_other_rub"] == 0
    assert t["commission_rub"] == 320 and t["spp_pct"] == 25
    # старые данные без цены до СПП — разбора нет, остальное работает
    old = [{**rows[0]}]; del old[0]["retailPriceWithDiscRub"]
    assert profit_report(report_days(old), {}, {})["products"][0]["commission_rate_pct"] is None


def test_foreign_currency_report_to_rubles():
    """Кабинет WB Беларусь: отчёт в BYN переводится в рубли по курсу дня, проценты и штуки не меняются."""
    from app import fx
    from app.finance import to_rub, row_currency
    rows = [{"nmId": 7, "docTypeName": "Продажа", "sellerOperName": "Продажа", "quantity": 1, "rrDate": "2026-11-20",
             "currencyName": "BYN", "retailPriceWithDiscRub": "40", "retailAmount": "30", "forPay": "27.2",
             "commissionPercent": 32, "deliveryService": "2"}]
    assert fx.code(row_currency(rows[0])) == "BYN" and fx.code("бел. руб") == "BYN" and fx.code("руб") == "RUB"
    r = to_rub(rows, {"2026-11-20": 25.0})[0]
    assert r["retailAmount"] == 750 and r["forPay"] == 680 and r["deliveryService"] == 50
    assert r["commissionPercent"] == 32 and r["quantity"] == 1
    d = report_days([r])[0]
    assert d["retail"] == 750 and d["base"] == 1000 and d["logistics"] == 50


def test_connection_status_levels():
    """Статус подключения: истёкший токен и нет обязательных разделов — ошибка; лимит WB — замечание."""
    import json
    from datetime import datetime, timedelta, timezone
    from app.main import connection_status
    from app.models import Seller
    t = datetime.now(timezone.utc)
    ok = {k: True for k in ("promotion", "statistics", "analytics", "finance", "content", "supplies", "prices", "feedbacks", "chat")}
    s = Seller(platform="wb", scopes=json.dumps(ok), token_exp=t + timedelta(days=100), last_sync=t, halted=False)
    assert connection_status(s)["level"] == "ok"
    s.token_exp = t + timedelta(days=5)
    assert connection_status(s)["level"] == "warn"
    s.token_exp = t - timedelta(days=1)
    assert connection_status(s)["level"] == "error"
    s.token_exp, s.scopes = t + timedelta(days=100), json.dumps({**ok, "finance": False, "chat": False})
    st = connection_status(s)
    assert st["level"] == "error" and any("Финансы" in i for i in st["issues"]) and any("Чат" in i for i in st["issues"])
    s.scopes, s.last_error = json.dumps(ok), "Реклама: WB ограничил запросы на 60 с"
    assert connection_status(s)["level"] == "warn"
    oz = Seller(platform="ozon", scopes=json.dumps({"seller": True, "performance": "none"}), last_sync=None, halted=False)
    st = connection_status(oz)
    assert st["level"] == "loading" and "Реклама Ozon не подключена" in st["issues"][0]


def test_gross_margin_not_used_for_bids():
    """Без себестоимости: прибыль с единицы до себестоимости считается, а ДРР для ставок — нет."""
    from app import economics
    p = {"net_qty": 20, "revenue": 20000.0, "for_pay": 16000.0, "logistics": 2000.0, "storage": 0.0, "penalty": 0.0,
         "deduction": 0.0, "acceptance": 0.0, "rebill": 0.0}
    e = economics.unit_economics(p, None, 30.0, None)
    assert e["gross_unit"] == 700.0 and e["margin_unit"] is None
    assert e["breakeven_drr"] is None and e["recommended_drr"] is None
    assert economics.target_drr(e, None)[0] is None


def test_dashboard_merge_two_shops():
    """Общая сводка: суммы складываются, ДРР и средний чек считаются из сумм, товары помнят магазин."""
    from datetime import date
    from app import dashboard, dashboard_all
    today = date(2026, 12, 10)
    def shop(k):
        sales = [{"nm_id": 1, "day": f"2026-12-{d:02d}", "orders_qty": 2 * k, "orders_sum": 1000.0 * k, "sales_qty": k,
                  "sales_sum": 400.0 * k, "returns_qty": 0, "buyer_sum": 800.0 * k, "fbs_qty": 0, "cancels": 0, "subject": "Свечи"}
                 for d in range(1, 11)]
        ads = [{"nm_id": 1, "day": f"2026-12-{d:02d}", "spend": 100.0 * k, "views": 1000, "clicks": 10, "orders": 1}
               for d in range(1, 11)]
        d = dashboard.build(sales, ads, {}, 7, today, "2026-11-01", "2026-11-01", [], None)
        d["products"] = [{"nm_id": 1, "orders_sum": 7000.0 * k}]
        return d
    a, b = shop(1), shop(3)
    m = dashboard_all.merge([({"id": 1, "name": "A"}, a), ({"id": 2, "name": "B"}, b)])
    assert m["totals"]["orders_sum"] == a["totals"]["orders_sum"] + b["totals"]["orders_sum"] == 28000
    assert m["totals"]["ad_spend"] == 2800 and m["totals"]["drr"] == 10.0     # 2800 / 28000, не среднее ДРР
    assert m["totals"]["avg_check"] == 500 and len(m["current"]) == 7
    assert m["current"][0]["orders_sum"] == 4000
    assert [(p["shop_id"], p["shop"]) for p in m["products"]] == [(2, "B"), (1, "A")]
    assert dashboard_all.merge([]) == {}
