"""Сводка по продажам и остаткам для пульта и виртуального менеджера. Чистая логика.

Все цифры считает код. Языковая модель получает готовую сводку и только объясняет её.
"""
from datetime import date, timedelta
from typing import Optional


def _sum(rows, keys):
    return {k: sum(r.get(k) or 0 for r in rows) for k in keys}


def _change(cur: float, prev: float) -> Optional[float]:
    return round((cur - prev) / prev * 100, 1) if prev else None


KEYS = ("orders_qty", "orders_sum", "cancels", "sales_qty", "sales_sum", "returns_qty")
BUYOUT_KEYS = ("sales_qty", "sales_sum", "returns_qty")


def buyouts_loaded(platform: str, rows) -> bool:
    """Загружает ли сервис выкупы и возвраты. У Ozon пока только заказы: нули в SaleDay — не ноль выкупов."""
    return platform != "ozon" or any(r.sales_qty or r.sales_sum or r.returns_qty for r in rows)


def build_digest(days: list[dict], stocks: dict[int, dict], ads: dict[int, dict], today: date,
                 complete: bool = True, buyouts: bool = True) -> dict:
    """days: строки {nm_id, day 'YYYY-MM-DD', orders_qty, orders_sum, cancels, sales_qty, sales_sum, returns_qty}.
    stocks: {nm_id: {quantity, in_way, article, subject}}.  ads: {nm_id: {spend, orders, revenue}}.

    Недели считаются по полным дням: последние 7 дней до вчера против 7 дней перед ними.
    complete=False — за эти две недели есть незагруженные дни: падение заказов не утверждаем.
    buyouts=False — выкупы площадки не загружаются: None, а не ноль.
    """
    d = lambda n: (today - timedelta(days=n)).isoformat()  # noqa: E731
    cur_from, cur_to, prev_from, prev_to = d(7), d(1), d(14), d(8)
    by_nm: dict[int, list[dict]] = {}
    for r in days:
        by_nm.setdefault(r["nm_id"], []).append(r)

    def period(rows, lo, hi):
        return _sum([r for r in rows if lo <= r["day"] <= hi], KEYS)

    products = []
    for nm_id in sorted(set(by_nm) | set(stocks) | set(ads)):
        rows = by_nm.get(nm_id, [])
        cur, prev = period(rows, cur_from, cur_to), period(rows, prev_from, prev_to)
        month, two_weeks = period(rows, d(30), d(1)), period(rows, d(14), d(1))
        st, ad = stocks.get(nm_id, {}), ads.get(nm_id, {})
        per_day = two_weeks["orders_qty"] / 14
        quantity = st.get("quantity")
        products.append({
            "nm_id": nm_id, "article": st.get("article") or next((r.get("article") for r in rows if r.get("article")), None),
            "subject": st.get("subject"),
            "orders_qty_7": cur["orders_qty"], "orders_sum_7": round(cur["orders_sum"]),
            "orders_qty_prev_7": prev["orders_qty"], "orders_change_pct": _change(cur["orders_sum"], prev["orders_sum"]),
            "orders_today": period(rows, today.isoformat(), today.isoformat())["orders_qty"],
            "orders_qty_30": month["orders_qty"], "sales_qty_30": month["sales_qty"],
            "returns_qty_30": month["returns_qty"],
            # грубая оценка: выкупы приходят позже заказов, поэтому на растущих продажах занижена
            "buyout_pct_30": round(month["sales_qty"] / month["orders_qty"] * 100) if month["orders_qty"] else None,
            "stock": quantity, "in_way": st.get("in_way"),
            "days_left": round(quantity / per_day, 1) if quantity is not None and per_day > 0 else None,
            "ad_spend": round(ad.get("spend") or 0), "ad_orders": ad.get("orders") or 0,
            "ad_drr_pct": round(ad["spend"] / ad["revenue"] * 100, 1) if ad.get("revenue") else None,
        })
    products.sort(key=lambda p: -p["orders_sum_7"])

    cur, prev = period(days, cur_from, cur_to), period(days, prev_from, prev_to)
    alerts = []
    for p in products:
        name = f"арт. {p['nm_id']}" + (f" ({p['article']})" if p["article"] else "")
        if p["stock"] == 0 and p["ad_spend"] > 0:
            alerts.append(f"{name}: товара нет на складах, а реклама потратила {p['ad_spend']} ₽")
        elif p["days_left"] is not None and p["days_left"] < 10:
            alerts.append(f"{name}: остатка хватит на {p['days_left']:g} дн. (осталось {p['stock']} шт.)")
        if complete and p["orders_qty_prev_7"] >= 10 and (p["orders_change_pct"] or 0) <= -30:
            alerts.append(f"{name}: заказы упали на {abs(p['orders_change_pct']):g}% к прошлой неделе")
        if p["ad_spend"] >= 500 and p["ad_orders"] == 0:
            alerts.append(f"{name}: реклама потратила {p['ad_spend']} ₽ без заказов")
    out = {
        "date": today.isoformat(),
        "week": {"from": cur_from, "to": cur_to, **{k: round(v) for k, v in cur.items()},
                 "orders_change_pct": _change(cur["orders_sum"], prev["orders_sum"]) if complete else None},
        "prev_week": {"from": prev_from, "to": prev_to, **{k: round(v) for k, v in prev.items()}},
        "today": {k: round(v) for k, v in period(days, today.isoformat(), today.isoformat()).items()},
        "stock_total": sum(p["stock"] or 0 for p in products),
        "ad_spend_total": sum(p["ad_spend"] for p in products),
        "complete": complete, "alerts": alerts, "products": products,
    }
    if not buyouts:
        for k in ("week", "prev_week", "today"):
            out[k].update(dict.fromkeys(BUYOUT_KEYS))
        for p in products:
            p.update(sales_qty_30=None, returns_qty_30=None, buyout_pct_30=None)
            if not ads:  # расход тоже неизвестен
                p.update(ad_spend=None, ad_orders=None)
        out["ad_spend_total"] = out["ad_spend_total"] if ads else None
    return out
