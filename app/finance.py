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
# операции, в которых quantity — проданные/возвращённые штуки (компенсации и корректировки не в счёт)
QTY_OPERATIONS = ("продажа", "возврат")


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
            **{k: 0.0 for k in AMOUNT_FIELDS}, "commission_pct_sum": 0.0, "commission_pct_n": 0})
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
        for field, names in AMOUNT_FIELDS.items():
            value = _num(_get(r, *names, default=0))
            x[field] += value * sign if field in ("retail", "for_pay") else value
        pct = _get(r, "commissionpercent", "ppvzkvwprc")
        if pct is not None and doc and sign > 0:
            x["commission_pct_sum"] += _num(pct)
            x["commission_pct_n"] += 1
    return list(out.values())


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

    Прибыль товара = к перечислению − логистика − возмещение перевозки − штрафы − удержания − приёмка − хранение
                     − себестоимость × (продажи − возвраты) − реклама.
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
                                          **{k: 0.0 for k in AMOUNT_FIELDS}, "commission_pct_sum": 0.0,
                                          "commission_pct_n": 0})
        x["article"] = x["article"] or d.get("article")
        for k in ("sales_qty", "returns_qty", *AMOUNT_FIELDS, "commission_pct_sum", "commission_pct_n"):
            x[k] += d.get(k) or 0
    shop = by_nm.pop(0, None)
    for nm in ads:
        by_nm.setdefault(nm, {"nm_id": nm, "article": None, "sales_qty": 0, "returns_qty": 0,
                              **{k: 0.0 for k in AMOUNT_FIELDS}, "commission_pct_sum": 0.0, "commission_pct_n": 0})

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
            "logistics": round(x["logistics"], 2), "rebill": round(x["rebill"], 2), "storage": round(x["storage"], 2),
            "penalty": round(x["penalty"], 2), "deduction": round(x["deduction"], 2),
            "acceptance": round(x["acceptance"], 2), "ads": round(ad, 2), "cost_price": cost,
            "cogs": round(cogs, 2), "tax": round(tax, 2), "vat": round(vat_by_nm.get(nm, 0.0), 2), "profit": round(profit, 2) if cost is not None or not net_qty else None,
            "profit_per_unit": round(profit / net_qty, 2) if net_qty > 0 and cost is not None else None,
            "margin_pct": round(profit / x["retail"] * 100, 1) if x["retail"] and cost is not None else None,
            "drr_pct": round(ad / x["retail"] * 100, 1) if x["retail"] else None,
        })
    rev_abc = abc({p["nm_id"]: p["revenue"] for p in products})
    prof_abc = abc({p["nm_id"]: p["profit"] or 0 for p in products})
    for p in products:
        p["abc_revenue"], p["abc_profit"] = rev_abc[p["nm_id"]], prof_abc[p["nm_id"]]
    products.sort(key=lambda p: -p["revenue"])

    shop_costs = {k: round(shop[k], 2) for k in EXPENSE_FIELDS} if shop else {}
    shop_extra = sum(shop_costs.values()) - (shop["for_pay"] if shop else 0)
    totals = {k: round(sum(p[k] or 0 for p in products), 2)
              for k in ("revenue", "for_pay", "wb_fee", *EXPENSE_FIELDS, "ads", "cogs", "tax", "vat")}
    totals["net_qty"] = sum(p["net_qty"] for p in products)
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
    return {"products": products, "totals": totals, "shop_costs": shop_costs,
            "missing_cost": sorted(missing_cost),
            "abc_counts": {g: sum(1 for p in products if p["abc_revenue"] == g) for g in "ABC"}}
