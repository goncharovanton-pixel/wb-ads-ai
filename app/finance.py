"""Финансы: разбор детального отчёта WB о реализации, прибыль по товарам и ABC. Чистая логика.

Названия полей отчёта WB меняет (snake_case в старой версии, camelCase в новой), поэтому поля
ищутся по нормализованному имени: без подчёркиваний и в нижнем регистре.
"""
from typing import Any, Optional

from . import taxes

AMOUNT_FIELDS = {  # наше поле -> варианты имени в отчёте WB (нормализованные)
    "retail": ("retailamount",),                    # продажа по цене покупателя
    "for_pay": ("ppvzforpay", "forpay"),            # к перечислению продавцу
    # логистика в рублях: deliveryRub в старом отчёте, deliveryService в новом.
    # deliveryAmount / delivery_amount — это КОЛИЧЕСТВО доставок, не деньги, сюда не брать.
    "logistics": ("deliveryrub", "deliveryservice"),
    "rebill": ("rebilllogisticcost",),              # возмещение издержек по перевозке/перемещению
    "storage": ("paidstorage", "storagefee"),
    "penalty": ("penalty",),
    "deduction": ("deduction",),
    "acceptance": ("paidacceptance", "acceptance"),
}
EXPENSE_FIELDS = ("logistics", "rebill", "storage", "penalty", "deduction", "acceptance")
# Удержания (deduction) WB складывает в одно поле: реклама, оплаченная с баланса (взаиморасчёт), погашение
# кредитов и займов WB, прочее. Вид удержания — в bonusTypeName. Реклама уже берётся из статистики кампаний,
# кредит — не расход, а возврат долга, поэтому в прибыль идут только «прочие» удержания (deduction).
DEDUCTION_KINDS = {  # вид -> слова в bonusTypeName (в нижнем регистре)
    "deduction_loan": ("кредит", "займ", "заём", "заем", "рассрочк", "овердрафт"),
    "deduction_ads": ("продвижени", "реклам", "вб.медиа", "wb.медиа", "буст"),
}
INFO_FIELDS = tuple(DEDUCTION_KINDS)  # показываются, но в прибыль не вычитаются
# Комиссия WB по ставке категории берётся с цены после скидки продавца (до СПП), а скидку постоянного покупателя
# (СПП) WB оплачивает из этой комиссии. Поэтому «продажа − к перечислению» (фактическая доля WB) намного меньше
# ставки. Для разбора храним цену до СПП (base) и комиссию по ставке (commission_rub) по продажам и возвратам.
COMMISSION_FIELDS = ("base", "commission_rub")


def deduction_kind(name: str) -> str:
    """Вид удержания по его названию в отчёте: deduction_loan, deduction_ads или deduction (прочее)."""
    low = (name or "").lower()
    for kind, words in DEDUCTION_KINDS.items():
        if any(w in low for w in words):
            return kind
    return "deduction"
# операции, в которых quantity — проданные/возвращённые штуки (компенсации и корректировки не в счёт)
QTY_OPERATIONS = ("продажа", "возврат")


# Денежные поля отчёта (нормализованные имена): у кабинета другой страны они в валюте расчётов (BYN и т. п.)
# и переводятся в рубли по курсу ЦБ на день строки. Проценты и количества не трогаем.
MONEY_KEYS = {n for names in AMOUNT_FIELDS.values() for n in names} | {
    "retailpricewithdiscrub", "retailpricewithdisc", "retailpricewithdiscount", "pricewithdisc",
    "pricewithdiscount", "retailprice", "ppvzsalescommission", "ppvzvw", "ppvzvwnds",
    "acquiringfee", "ppvzreward", "additionalpayment", "cashbackamount", "cashbackdiscount", "deliveryrub"}


def row_day(row: dict) -> str:
    r = _norm(row)
    return str(_get(r, "rrdate", "rrdt", "saledt", "datefrom", default=""))[:10]


def row_currency(row: dict):
    return _get(_norm(row), "currencyname", "currency")


def to_rub(rows: list, rate_by_day: dict[str, float]) -> list:
    """Копия строк отчёта с денежными полями в рублях (курс дня строки; без курса строка остаётся как есть)."""
    out = []
    for row in rows or []:
        k = rate_by_day.get(row_day(row))
        if not k:
            out.append(row)
            continue
        out.append({key: (round(_num(v) * k, 2) if str(key).replace("_", "").lower() in MONEY_KEYS
                          and v not in (None, "") else v) for key, v in row.items()})
    return out


def _norm(row: dict) -> dict:
    return {str(k).replace("_", "").lower(): v for k, v in row.items()}


def _num(v: Any) -> float:
    try:
        return float(str(v).replace(",", ".")) if v not in (None, "") else 0.0
    except ValueError:
        return 0.0


def _get(row: dict, *names, default=None):
    for n in names:
        if n in row and row[n] not in (None, ""):
            return row[n]
    return default


def report_days(rows: Any) -> list[dict]:
    """Строки отчёта о реализации -> агрегаты «товар × день». nm_id 0 — расходы магазина
    без привязки к товару (часто хранение, удержания, приёмка)."""
    out: dict[tuple[int, str], dict] = {}
    for raw in rows or []:
        r = _norm(raw)
        nm = int(_num(_get(r, "nmid", default=0)))
        day = str(_get(r, "rrdate", "rrdt", "saledt", "datefrom", default=""))[:10]
        if len(day) != 10:
            continue
        x = out.setdefault((nm, day), {
            "nm_id": nm, "day": day, "article": None, "sales_qty": 0, "returns_qty": 0,
            **{k: 0.0 for k in AMOUNT_FIELDS}, **{k: 0.0 for k in INFO_FIELDS}, **{k: 0.0 for k in COMMISSION_FIELDS},
            "commission_pct_sum": 0.0, "commission_pct_n": 0})
        x["article"] = x["article"] or _get(r, "saname", "supplierarticle", "vendorcode")
        doc = str(_get(r, "doctypename", default="")).lower()
        sign = -1 if "возврат" in doc else 1
        qty = int(_num(_get(r, "quantity", default=0)))
        oper = str(_get(r, "selleropername", "supplieropername", default=doc)).lower()
        if doc and oper in QTY_OPERATIONS:
            if sign > 0:
                x["sales_qty"] += qty
            else:
                x["returns_qty"] += qty
            base = _num(_get(r, "retailpricewithdiscrub", "retailpricewithdisc", "retailpricewithdiscount",
                             "pricewithdisc", "pricewithdiscount", default=0)) * qty * sign
            x["base"] += base
            x["commission_rub"] += base * _num(_get(r, "commissionpercent", default=0)) / 100
        for field, names in AMOUNT_FIELDS.items():
            value = _num(_get(r, *names, default=0))
            if field == "deduction":  # удержание — в свою корзину по виду
                x[deduction_kind(str(_get(r, "bonustypename", default="")))] += value
                continue
            x[field] += value * sign if field in ("retail", "for_pay") else value
        pct = _get(r, "commissionpercent", "ppvzkvwprc")
        if pct is not None and doc and sign > 0:
            x["commission_pct_sum"] += _num(pct)
            x["commission_pct_n"] += 1
    return list(out.values())


def deduction_types(rows: Any) -> list[dict]:
    """Удержания по дням и названиям (bonusTypeName) — чтобы владелец видел, что именно удержано,
    и мог проверить, верно ли сервис отнёс удержание к рекламе или кредиту."""
    out: dict[tuple[str, str], float] = {}
    for raw in rows or []:
        r = _norm(raw)
        value = _num(_get(r, "deduction", default=0))
        day = str(_get(r, "rrdate", "rrdt", "saledt", "datefrom", default=""))[:10]
        if not value or len(day) != 10:
            continue
        name = str(_get(r, "bonustypename", default="") or "без названия").strip()
        out[(day, name)] = out.get((day, name), 0.0) + value
    return [{"day": d, "name": n, "kind": deduction_kind(n), "amount": round(v, 2)} for (d, n), v in out.items()]


def _commission_split(base: float, commission: float, retail: float, wb_fee: float) -> dict:
    """Из чего сложилась доля WB: комиссия по ставке − СПП, которую WB оплатил покупателю, + прочее
    (эквайринг, корректировки). Пусто, если в отчёте нет цены до СПП (старые данные)."""
    if not base:
        return {"base": 0.0, "commission_rub": 0.0, "commission_rate_pct": None, "spp_rub": None, "spp_pct": None,
                "wb_other_rub": None}
    spp = base - retail
    return {"base": round(base, 2), "commission_rub": round(commission, 2),
            "commission_rate_pct": round(commission / base * 100, 1),
            "spp_rub": round(spp, 2), "spp_pct": round(spp / base * 100, 1),
            "wb_other_rub": round(wb_fee - (commission - spp), 2)}


def abc(values: dict[Any, float], a: float = 80.0, b: float = 95.0) -> dict[Any, str]:
    """ABC по вкладу: A — товары, дающие первые 80 % суммы, B — до 95 %, C — остальные.
    Нулевые и отрицательные значения всегда C."""
    positive = sorted(((k, v) for k, v in values.items() if v > 0), key=lambda kv: -kv[1])
    total = sum(v for _, v in positive)
    out = {k: "C" for k in values}
    acc = 0.0
    for k, v in positive:
        share_before = acc / total * 100 if total else 100
        out[k] = "A" if share_before < a else "B" if share_before < b else "C"
        acc += v
    return out


def profit_report(days: list[dict], costs, ads: dict[int, float],
                  articles: Optional[dict[int, str]] = None, tax_book=None) -> dict:
    """days — агрегаты report_days за период; ads — расход на рекламу за период.
    costs — себестоимость единицы: словарь «товар -> цена» или CostBook (история: цена на день продажи).

    Прибыль товара = к перечислению − логистика − возмещение перевозки − штрафы − прочие удержания − приёмка
                     − хранение − себестоимость × (продажи − возвраты) − реклама.
    Удержания за рекламу (она уже в «реклама») и за кредит WB (возврат долга) не вычитаются, а показываются.
    Расходы без товара (nm_id 0) показываются отдельно и вычитаются только из итога магазина.
    """
    cost_at = costs.at if hasattr(costs, "at") else (lambda nm, day: costs.get(nm))
    by_nm: dict[int, dict] = {}
    cogs_by_nm: dict[int, float] = {}
    tax_by_nm: dict[int, float] = {}
    vat_by_nm: dict[int, float] = {}
    last_day = max((d.get("day") or "" for d in days), default="")
    for d in days:
        if d["nm_id"] and tax_book:  # налоги с оборота — по ставке дня продажи
            t, v = taxes.turnover(tax_book.at(d.get("day") or ""), d.get("retail") or 0, d.get("for_pay") or 0)
            tax_by_nm[d["nm_id"]] = tax_by_nm.get(d["nm_id"], 0.0) + t
            vat_by_nm[d["nm_id"]] = vat_by_nm.get(d["nm_id"], 0.0) + v
        if d["nm_id"] and (d.get("sales_qty") or d.get("returns_qty")):
            c = cost_at(d["nm_id"], d.get("day") or "")
            if c is not None:
                cogs_by_nm[d["nm_id"]] = cogs_by_nm.get(d["nm_id"], 0.0) + c * ((d.get("sales_qty") or 0) - (d.get("returns_qty") or 0))
        x = by_nm.setdefault(d["nm_id"], {"nm_id": d["nm_id"], "article": None, "sales_qty": 0, "returns_qty": 0,
                                          **{k: 0.0 for k in AMOUNT_FIELDS}, **{k: 0.0 for k in INFO_FIELDS},
                                          **{k: 0.0 for k in COMMISSION_FIELDS}, "commission_pct_sum": 0.0, "commission_pct_n": 0})
        x["article"] = x["article"] or d.get("article")
        for k in ("sales_qty", "returns_qty", *AMOUNT_FIELDS, *INFO_FIELDS, *COMMISSION_FIELDS, "commission_pct_sum", "commission_pct_n"):
            x[k] += d.get(k) or 0
    shop = by_nm.pop(0, None)
    for nm in ads:
        by_nm.setdefault(nm, {"nm_id": nm, "article": None, "sales_qty": 0, "returns_qty": 0,
                              **{k: 0.0 for k in AMOUNT_FIELDS}, **{k: 0.0 for k in INFO_FIELDS},
                              **{k: 0.0 for k in COMMISSION_FIELDS}, "commission_pct_sum": 0.0, "commission_pct_n": 0})

    products, missing_cost = [], []
    for nm, x in by_nm.items():
        net_qty = x["sales_qty"] - x["returns_qty"]
        has_cost = nm in costs
        cogs = cogs_by_nm.get(nm, 0.0)
        # в отчёте — средняя себестоимость за период (при смене цены в периоде она между старой и новой)
        cost = (round(cogs / net_qty, 2) if net_qty > 0 else costs.get(nm)) if has_cost else None
        if cost is None and net_qty:
            missing_cost.append(nm)
        wb_fee = x["retail"] - x["for_pay"]
        expenses = sum(x[k] for k in EXPENSE_FIELDS)
        ad = ads.get(nm, 0.0)
        tax = tax_by_nm.get(nm, 0.0) + vat_by_nm.get(nm, 0.0)
        profit = x["for_pay"] - expenses - cogs - ad - tax
        products.append({
            "nm_id": nm, "article": x["article"] or (articles or {}).get(nm),
            "sales_qty": x["sales_qty"], "returns_qty": x["returns_qty"], "net_qty": net_qty,
            "revenue": round(x["retail"], 2), "for_pay": round(x["for_pay"], 2),
            "wb_fee": round(wb_fee, 2),
            "wb_fee_pct": round(wb_fee / x["retail"] * 100, 1) if x["retail"] else None,
            "commission_pct": round(x["commission_pct_sum"] / x["commission_pct_n"], 1) if x["commission_pct_n"] else None,
            **_commission_split(x["base"], x["commission_rub"], x["retail"], wb_fee),
            "logistics": round(x["logistics"], 2), "rebill": round(x["rebill"], 2), "storage": round(x["storage"], 2),
            "penalty": round(x["penalty"], 2), "deduction": round(x["deduction"], 2),
            "acceptance": round(x["acceptance"], 2), "ads": round(ad, 2),
            **{k: round(x[k], 2) for k in INFO_FIELDS}, "cost_price": cost,
            # себестоимость не указана — прибыль без неё: всё, что осталось после удержаний WB, рекламы и налогов.
            # Укажут себестоимость — отчёт пересчитается сам (cost_missing подсказывает панели, что цифра завышена)
            "cogs": round(cogs, 2), "tax": round(tax, 2), "vat": round(vat_by_nm.get(nm, 0.0), 2), "profit": round(profit, 2),
            "cost_missing": cost is None and net_qty > 0,
            "profit_per_unit": round(profit / net_qty, 2) if net_qty > 0 else None,
            "margin_pct": round(profit / x["retail"] * 100, 1) if x["retail"] else None,
            "drr_pct": round(ad / x["retail"] * 100, 1) if x["retail"] else None,
        })
    rev_abc = abc({p["nm_id"]: p["revenue"] for p in products})
    prof_abc = abc({p["nm_id"]: p["profit"] or 0 for p in products})
    for p in products:
        p["abc_revenue"], p["abc_profit"] = rev_abc[p["nm_id"]], prof_abc[p["nm_id"]]
    products.sort(key=lambda p: -p["revenue"])

    shop_costs = {k: round(shop[k], 2) for k in EXPENSE_FIELDS} if shop else {}
    shop_extra = sum(shop_costs.values()) - (shop["for_pay"] if shop else 0)
    shop_info = {k: round(shop[k], 2) for k in INFO_FIELDS} if shop else {}
    totals = {k: round(sum(p[k] or 0 for p in products), 2)
              for k in ("revenue", "for_pay", "wb_fee", *EXPENSE_FIELDS, "ads", "cogs", "tax", "vat")}
    totals["net_qty"] = sum(p["net_qty"] for p in products)
    if any(p["base"] for p in products):
        totals.update(_commission_split(sum(p["base"] for p in products), sum(p["commission_rub"] for p in products),
                                        totals["revenue"], totals["wb_fee"]))
    # удержания за рекламу с баланса и за кредит: по товарам и без товара вместе, в прибыль не входят
    for k in INFO_FIELDS:
        totals[k] = round(sum(p[k] for p in products) + shop_info.get(k, 0.0), 2)
    products_profit = sum(p["profit"] or 0 for p in products)
    before = products_profit - shop_extra
    # налог с прибыли (УСН 15 %, ОСНО) — на итог периода, по режиму на его последний день
    setting = tax_book.at(last_day) if tax_book else None
    income = totals["revenue"] - totals["vat"]
    totals["tax_profit"] = round(taxes.on_profit(setting, before, income), 2)
    totals["tax"] = round(totals["tax"] + totals["tax_profit"], 2)
    totals["profit_before_tax"] = round(before + totals["tax"] - totals["tax_profit"], 2)
    totals["profit"] = round(before - totals["tax_profit"], 2)
    totals["tax_label"] = taxes.label(setting)
    totals["tax_mode"] = setting["mode"] if setting else None
    totals["tax_vat_rate"] = (setting.get("vat_rate") or 0.0) if setting else 0.0
    totals["tax_turnover"] = round(totals["tax"] - totals["vat"] - totals["tax_profit"], 2)  # УСН/АУСН «Доходы»
    pbt = totals["profit_before_tax"]
    totals["tax_pct_revenue"] = round(totals["tax"] / totals["revenue"] * 100, 1) if totals["revenue"] else None
    totals["tax_pct_profit"] = round(totals["tax"] / pbt * 100, 1) if pbt > 0 else None
    totals["margin_pct"] = round(totals["profit"] / totals["revenue"] * 100, 1) if totals["revenue"] else None
    return {"products": products, "totals": totals, "shop_costs": shop_costs, "shop_info": shop_info,
            "missing_cost": sorted(missing_cost),
            "abc_counts": {g: sum(1 for p in products if p["abc_revenue"] == g) for g in "ABC"}}
