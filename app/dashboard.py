"""Сводка магазина: ряды по дням за период и прошлый такой же период, оценка прибыли. Чистая логика.

Оценка прибыли по дням (оперативная, до финотчёта WB): выкупленные штуки × маржа единицы до рекламы
(из себестоимости и финотчёта, economics.py) − реклама. Считается только по товарам, у которых маржа
известна; доля таких товаров в выкупах показывается рядом, чтобы цифре не верили больше, чем она стоит.
"""
from datetime import date, timedelta
from typing import Optional

METRICS = ("orders_qty", "orders_sum", "sales_qty", "sales_sum", "returns_qty", "ad_spend", "profit")


def _days(start: date, n: int) -> list[str]:
    return [(start + timedelta(days=i)).isoformat() for i in range(n)]


def _pct(cur: Optional[float], prev: Optional[float]) -> Optional[float]:
    if cur is None or prev is None or prev == 0:
        return None
    return round((cur - prev) / abs(prev) * 100, 1)


def build(sales: list[dict], ads: list[dict], margins: dict[int, Optional[float]], n: int, today: date,
          ad_history_from: Optional[str] = None, sales_history_from: Optional[str] = None) -> dict:
    """sales — строки SaleDay (nm_id, day, orders_qty, orders_sum, sales_qty, sales_sum, returns_qty);
    ads — строки AdDay (nm_id, day, spend); margins — маржа единицы до рекламы по товару.
    ad_history_from, sales_history_from — с какого дня есть данные (раньше — неизвестно, а не ноль)."""
    cur_days = _days(today - timedelta(days=n - 1), n)
    prev_days = _days(today - timedelta(days=2 * n - 1), n)
    want = set(cur_days) | set(prev_days)
    by_day = {d: {m: 0.0 for m in METRICS} | {"covered_sales": 0.0} for d in want}
    for r in sales:
        d = by_day.get(r["day"])
        if d is None:
            continue
        for k in ("orders_qty", "orders_sum", "sales_qty", "sales_sum", "returns_qty"):
            d[k] += r.get(k) or 0
        m = margins.get(r["nm_id"])
        if m is not None:
            d["profit"] += ((r.get("sales_qty") or 0) - (r.get("returns_qty") or 0)) * m
            d["covered_sales"] += r.get("sales_sum") or 0
    for a in ads:
        d = by_day.get(a["day"])
        if d is None:
            continue
        d["ad_spend"] += a.get("spend") or 0
        if margins.get(a["nm_id"]) is not None:
            d["profit"] -= a.get("spend") or 0

    def series(days: list[str]) -> list[dict]:
        out = []
        for day in days:
            d = by_day[day]
            known = sales_history_from is None or day >= sales_history_from
            out.append({"day": day, **{m: round(d[m], 2) if known else None for m in METRICS},
                        "drr": round(d["ad_spend"] / d["orders_sum"] * 100, 1) if known and d["orders_sum"] else None,
                        "ads_known": ad_history_from is None or day >= ad_history_from, "known": known})
        return out

    cur, prev = series(cur_days), series(prev_days)

    def total(rows: list[dict]) -> dict:
        t = {m: round(sum(r[m] or 0 for r in rows), 2) for m in METRICS}
        t["drr"] = round(t["ad_spend"] / t["orders_sum"] * 100, 1) if t["orders_sum"] else None
        t["avg_check"] = round(t["orders_sum"] / t["orders_qty"], 0) if t["orders_qty"] else None
        sold = t["sales_qty"]
        t["buyout_pct"] = round((sold - t["returns_qty"]) / sold * 100, 1) if sold else None
        t["ads_known"] = all(r["ads_known"] for r in rows)
        t["known"] = all(r["known"] for r in rows)
        return t

    tc, tp = total(cur), total(prev)
    if not tp["known"]:  # продажи прошлого периода собраны не полностью: сравнивать нельзя
        tp = {k: None for k in tp}
    elif not tp["ads_known"]:  # реклама прошлого периода неизвестна: сравнивать расход и прибыль нельзя
        tp["ad_spend"] = tp["drr"] = tp["profit"] = None
    covered = sum(by_day[d]["covered_sales"] for d in cur_days)
    delta = {k: _pct(tc.get(k), tp.get(k)) for k in
             ("orders_qty", "orders_sum", "sales_sum", "ad_spend", "profit", "avg_check")}
    delta["drr"] = (round(tc["drr"] - tp["drr"], 1) if tc["drr"] is not None and tp["drr"] is not None else None)
    return {"days": n, "from": cur_days[0], "to": cur_days[-1], "current": cur, "previous": prev,
            "totals": tc, "prev_totals": tp, "delta": delta,
            "profit_coverage_pct": round(covered / tc["sales_sum"] * 100, 0) if tc["sales_sum"] else None}


def revenue_structure(totals: dict, shop_costs: dict) -> dict:
    """Куда уходит выручка по финотчёту: доли от выручки по цене покупателя."""
    revenue = totals.get("revenue") or 0
    sc = shop_costs or {}
    parts = [
        ("cogs", "Себестоимость", totals.get("cogs") or 0),
        ("wb_fee", "Комиссия WB", totals.get("wb_fee") or 0),
        ("logistics", "Логистика", (totals.get("logistics") or 0) + (totals.get("rebill") or 0)
         + (sc.get("logistics") or 0) + (sc.get("rebill") or 0)),
        ("ads", "Реклама", totals.get("ads") or 0),
        ("other", "Хранение, приёмка, штрафы", sum((totals.get(k) or 0) + (sc.get(k) or 0)
                                                   for k in ("storage", "acceptance", "penalty"))),
        ("deduction", "Удержания WB", (totals.get("deduction") or 0) + (sc.get("deduction") or 0)),
    ]
    spent = sum(v for _, _, v in parts)
    rows = [{"key": k, "label": label, "value": round(v, 2),
             "pct": round(v / revenue * 100, 1) if revenue else None} for k, label, v in parts]
    profit = revenue - spent
    rows.append({"key": "profit", "label": "Прибыль" if profit >= 0 else "Убыток", "value": round(profit, 2),
                 "pct": round(profit / revenue * 100, 1) if revenue else None})
    return {"revenue": round(revenue, 2), "rows": rows}
