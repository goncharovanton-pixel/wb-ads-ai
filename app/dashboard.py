"""Сводка магазина: ряды по дням за период и прошлый такой же период, оценка прибыли. Чистая логика.

Оценка прибыли по дням (оперативная, до финотчёта WB): выкупленные штуки × маржа единицы до рекламы
(из себестоимости и финотчёта, economics.py) − реклама. Считается только по товарам, у которых маржа
известна; доля таких товаров в выкупах показывается рядом, чтобы цифре не верили больше, чем она стоит.
Реклама вычитается вся и ровно один раз: расход товара без маржи или без продаж — тоже расход.
"""
from datetime import date, timedelta
from typing import Optional

METRICS = ("orders_qty", "orders_sum", "sales_qty", "sales_sum", "returns_qty", "ad_spend", "profit",
           "buyer_sum", "fbs_qty", "cancels", "ad_views", "ad_clicks", "ad_orders",
           "open_count", "cart_count", "funnel_orders")
AD_METRICS = ("ad_spend", "ad_views", "ad_clicks", "ad_orders")
PERIODS = (7, 14, 30, 90)  # какие периоды умеет сервер; заканчиваются вчера: сегодняшние сутки ещё идут
FUNNEL = ("open_count", "cart_count", "funnel_orders")
BUYOUTS = ("sales_qty", "sales_sum", "returns_qty", "buyout_pct", "profit")  # прибыль считается от выкупов


def _ratio(a, b, k=100.0, digits=1):
    return round(a / b * k, digits) if a is not None and b else None


def derived(d: dict, funnel_known: bool = True) -> dict:
    """Производные показатели строки (день или итог): СПП, CTR, CPC, конверсии."""
    return {
        "drr": _ratio(d["ad_spend"], d["orders_sum"]) if d["orders_sum"] is not None else None,
        # СПП: насколько цена для покупателя ниже нашей цены со скидкой (скидку WB оплачивает WB)
        "spp": round(100 - d["buyer_sum"] / d["orders_sum"] * 100, 1) if d["orders_sum"] and d["buyer_sum"] else None,
        "ctr": _ratio(d["ad_clicks"], d["ad_views"], digits=2),
        "cpc": _ratio(d["ad_spend"], d["ad_clicks"], k=1, digits=1),
        "cart_conv": _ratio(d["cart_count"], d["open_count"]) if funnel_known else None,
        "order_conv": _ratio(d["funnel_orders"], d["cart_count"]) if funnel_known else None,
        "fbs_share": _ratio(d["fbs_qty"], d["orders_qty"]),
    }


def _days(start: date, n: int) -> list[str]:
    return [(start + timedelta(days=i)).isoformat() for i in range(n)]


def _pct(cur: Optional[float], prev: Optional[float]) -> Optional[float]:
    if cur is None or prev is None or prev == 0:
        return None
    return round((cur - prev) / abs(prev) * 100, 1)


def build(sales: list[dict], ads: list[dict], margins: dict[int, Optional[float]], n: int, today: date,
          ad_history_from: Optional[str] = None, sales_history_from: Optional[str] = None,
          funnel: Optional[list[dict]] = None, funnel_from: Optional[str] = None,
          sales_known: Optional[set] = None, ads_known: Optional[set] = None, prev_from: Optional[date] = None) -> dict:
    """sales — строки SaleDay (nm_id, day, orders_qty, orders_sum, sales_qty, sales_sum, returns_qty);
    ads — строки AdDay (nm_id, day, spend); margins — маржа единицы до рекламы по товару: число или
    функция дня (себестоимость меняется со временем — прошлые дни считаются по своей цене).
    today — последний день периода. ad_history_from, sales_history_from — с какого дня есть данные (раньше —
    неизвестно, а не ноль); sales_known, ads_known — точные множества полных дней (coverage.py), важнее первых.
    prev_from — первый день периода сравнения (по умолчанию — сразу перед текущим, той же длины)."""
    cur_days = _days(today - timedelta(days=n - 1), n)
    prev_days = _days(prev_from or today - timedelta(days=2 * n - 1), n)
    sale_day = lambda day: day in sales_known if sales_known is not None else (  # noqa: E731
        sales_history_from is None or day >= sales_history_from)
    ads_day = lambda day: day in ads_known if ads_known is not None else (  # noqa: E731
        ad_history_from is None or day >= ad_history_from)
    want = set(cur_days) | set(prev_days)
    by_day = {d: {m: 0.0 for m in METRICS} | {"covered_sales": 0.0, "ads_no_margin": 0.0, "uncovered_sales": 0.0}
              for d in want}
    for r in sales:
        d = by_day.get(r["day"])
        if d is None:
            continue
        for k in ("orders_qty", "orders_sum", "sales_qty", "sales_sum", "returns_qty", "buyer_sum", "fbs_qty", "cancels"):
            d[k] += r.get(k) or 0
        m = margins.get(r["nm_id"])
        if callable(m):
            m = m(r["day"])
        if m is not None:
            d["profit"] += ((r.get("sales_qty") or 0) - (r.get("returns_qty") or 0)) * m
            d["covered_sales"] += r.get("sales_sum") or 0
        else:
            d["uncovered_sales"] += r.get("sales_sum") or 0
    for a in ads:
        d = by_day.get(a["day"])
        if d is None:
            continue
        d["ad_spend"] += a.get("spend") or 0
        d["ad_views"] += a.get("views") or 0
        d["ad_clicks"] += a.get("clicks") or 0
        d["ad_orders"] += a.get("orders") or 0
        d["profit"] -= a.get("spend") or 0  # расход известен всегда: учитываем ровно один раз, даже без маржи товара
        if margins.get(a["nm_id"]) is None:
            d["ads_no_margin"] += a.get("spend") or 0  # доход этого товара неизвестен — итог неполный
    for f in funnel or []:
        d = by_day.get(f["day"])
        if d is None:
            continue
        d["open_count"] += f.get("open_count") or 0
        d["cart_count"] += f.get("cart_count") or 0
        d["funnel_orders"] += f.get("order_count") or 0

    def series(days: list[str]) -> list[dict]:
        out = []
        for day in days:
            d = by_day[day]
            known, a_known = sale_day(day), ads_day(day)
            f_known = funnel_from is not None and day >= funnel_from
            row = {"day": day, **{m: round(d[m], 2) if known else None for m in METRICS},
                   "ads_known": a_known, "known": known, "funnel_known": f_known}
            for m in AD_METRICS:  # реклама и заказы — разные источники: пропуск одного не прячет другой
                row[m] = round(d[m], 2) if a_known else None
            if not a_known:
                row["profit"] = None
            # известная часть расхода (нижняя граница): у неполного дня не пропадает, но полным расходом не считается
            row["ad_spend_known"] = round(d["ad_spend"], 2) if a_known or d["ad_spend"] else None
            for m in FUNNEL:
                row[m] = round(d[m]) if f_known else None
            row.update(derived({**row, **{m: row[m] or 0 for m in METRICS}}, f_known) if known else {k: None for k in derived({m: 0 for m in METRICS})})
            if not a_known:
                row["drr"] = row["ctr"] = row["cpc"] = None
            out.append(row)
        return out

    cur, prev = series(cur_days), series(prev_days)

    def total(rows: list[dict]) -> dict:
        t = {m: round(sum(r[m] or 0 for r in rows), 2) for m in METRICS}
        f_rows = [r for r in rows if r["funnel_known"]]
        t["funnel_days"] = len(f_rows)
        t.update(derived(t, bool(f_rows)))
        t["avg_check"] = round(t["orders_sum"] / t["orders_qty"], 0) if t["orders_qty"] else None
        sold = t["sales_qty"]
        t["buyout_pct"] = round((sold - t["returns_qty"]) / sold * 100, 1) if sold else None
        t["ads_known"] = all(r["ads_known"] for r in rows)
        t["known"] = all(r["known"] for r in rows)
        t["known_days"], t["ads_days"] = sum(r["known"] for r in rows), sum(r["ads_known"] for r in rows)
        known_spend = [r["ad_spend_known"] for r in rows if r["ad_spend_known"] is not None]
        t["ad_spend_known"] = round(sum(known_spend), 2) if known_spend else None
        if not (t["ads_known"] and t["known"]):  # без части расхода доля занижена, без части заказов — завышена
            t["drr"] = None
        if not t["ads_days"]:
            for m in (*AD_METRICS, "ctr", "cpc", "profit"):  # без расхода на рекламу прибыль не посчитать
                t[m] = None
        if not t["known_days"]:  # не загружено ни одного дня — это не нулевая выручка
            for m in METRICS:
                if m not in AD_METRICS and m not in FUNNEL:
                    t[m] = None
            t["drr"] = t["avg_check"] = t["buyout_pct"] = t["spp"] = t["fbs_share"] = None
        return t

    tc, tp = total(cur), total(prev)
    if not tp["known"]:  # продажи прошлого периода собраны не полностью: сравнивать нельзя
        tp = {k: None for k in tp}
    elif not tp["ads_known"]:  # реклама прошлого периода неизвестна: сравнивать расход и прибыль нельзя
        tp["ad_spend"] = tp["ad_spend_known"] = tp["drr"] = tp["profit"] = tp["ctr"] = tp["cpc"] = None
    cmp = dict(tc)  # неполный текущий период тоже не сравниваем: провал был бы ложным
    if not tc["known"]:
        cmp = {k: None for k in tc}
    elif not tc["ads_known"]:
        for k in ("ad_spend", "ad_spend_known", "drr", "profit", "ctr", "cpc"):
            cmp[k] = None
    if tp.get("funnel_days") is not None and tp["funnel_days"] < n:  # воронка прошлого периода неполная
        for k in (*FUNNEL, "cart_conv", "order_conv"):
            tp[k] = None
    if tc["funnel_days"] < n:  # в текущем периоде воронка есть не за все дни — суммы не сравнимы
        tc["funnel_partial"] = True
    covered = sum(by_day[d]["covered_sales"] for d in cur_days)
    ads_no_margin = round(sum(by_day[d]["ads_no_margin"] for d in cur_days), 2)
    delta = {k: _pct(cmp.get(k), tp.get(k)) for k in
             ("orders_qty", "orders_sum", "sales_qty", "sales_sum", "ad_spend", "profit", "avg_check", "cpc",
              "open_count", "cart_count", "returns_qty", "cancels")}
    for k in ("drr", "spp", "ctr", "cart_conv", "order_conv", "fbs_share"):  # проценты — разница в п. п.
        delta[k] = round(cmp[k] - tp[k], 1) if cmp.get(k) is not None and tp.get(k) is not None else None
    coverage_pct = round(covered / tc["sales_sum"] * 100, 0) if tc["sales_sum"] else (100 if tc["ad_spend"] else None)
    return {"days": n, "from": cur_days[0], "to": cur_days[-1], "current": cur, "previous": prev,
            "totals": tc, "prev_totals": tp, "delta": delta,
            "profit_coverage_pct": coverage_pct,
            # расход на товары с неизвестной маржой вычтен, но их доход неизвестен: прибыль — лишь известная часть.
            # То же, если за период есть незагруженные дни заказов или рекламы
            "profit_incomplete": bool(ads_no_margin) or covered < (tc["sales_sum"] or 0) or not (tc["known"] and tc["ads_known"]),
            "ad_spend_unknown_margin": ads_no_margin}


def hide_buyouts(d: dict) -> None:
    """Площадка не отдаёт выкупы (Ozon): None вместо нулей в рядах, итогах и товарах сводки магазина."""
    d["buyouts_known"] = False
    for row in (*d["current"], *d["previous"], d["totals"], d["prev_totals"], d["delta"], *d["products"]):
        row.update({k: None for k in BUYOUTS if k in row})
    for p in d["products"]:  # воронки и расхода по товарам у площадки тоже нет
        p.update(dict.fromkeys(("open_count",) if p["ad_spend"] else ("open_count", "ad_spend", "ad_orders", "drr")))
        p["ad_partial"] = p.get("ad_partial", False) and bool(p["ad_spend"])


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
        ("other", "Хранение и приёмка", sum((totals.get(k) or 0) + (sc.get(k) or 0) for k in ("storage", "acceptance"))),
        ("penalty", "Штрафы", (totals.get("penalty") or 0) + (sc.get("penalty") or 0)),
        ("deduction", "Прочие удержания WB", (totals.get("deduction") or 0) + (sc.get("deduction") or 0)),
        ("tax", "Налоги", totals.get("tax") or 0),
    ]
    spent = sum(v for _, _, v in parts)
    rows = [{"key": k, "label": label, "value": round(v, 2),
             "pct": round(v / revenue * 100, 1) if revenue else None} for k, label, v in parts]
    profit = revenue - spent
    rows.append({"key": "profit", "label": "Прибыль" if profit >= 0 else "Убыток", "value": round(profit, 2),
                 "pct": round(profit / revenue * 100, 1) if revenue else None})
    # не расходы: реклама с баланса уже в «Рекламе», погашение кредита WB — возврат долга
    return {"revenue": round(revenue, 2), "rows": rows,
            "deduction_ads": round(totals.get("deduction_ads") or 0, 2),
            "deduction_loan": round(totals.get("deduction_loan") or 0, 2)}


def products_table(sales: list[dict], ads: list[dict], funnel: list[dict], margins: dict, stocks: dict[int, dict],
                   info: dict[int, dict], cur: tuple[str, str], prev: tuple[str, str],
                   ads_complete: bool = True) -> list[dict]:
    """Все товары за период: заказы, выкупы, СПП, воронка, реклама, прибыль-оценка, остатки.
    margins: {nm: число или функция дня}; stocks: {nm: {quantity, wb_quantity, mp_quantity}};
    info: {nm: {article, abc}}; cur/prev — (первый день, последний день).
    ads_complete=False — реклама за период загружена не вся: расход товара — нижняя граница, ДРР неизвестна,
    прибыль — лишь по известному расходу."""
    rows: dict[int, dict] = {}

    def row(nm):
        return rows.setdefault(nm, {"nm_id": nm, "orders_qty": 0, "orders_sum": 0.0, "prev_orders_sum": 0.0,
                                    "sales_qty": 0, "returns_qty": 0, "buyer_sum": 0.0, "price_sum": 0.0,
                                    "ad_spend": 0.0, "ad_orders": 0, "open_count": 0, "cart_count": 0,
                                    "funnel_orders": 0, "profit": 0.0, "profit_known": False, "profit_partial": False,
                                    "orders_30": 0})
    inside = lambda day, span: span[0] <= day <= span[1]
    for r in sales:
        if inside(r["day"], cur):
            x = row(r["nm_id"])
            for k in ("orders_qty", "orders_sum", "sales_qty", "returns_qty", "buyer_sum"):
                x[k] += r.get(k) or 0
            if r.get("buyer_sum"):
                x["price_sum"] += r.get("orders_sum") or 0
            m = margins.get(r["nm_id"])
            m = m(r["day"]) if callable(m) else m
            if m is not None:
                x["profit"] += ((r.get("sales_qty") or 0) - (r.get("returns_qty") or 0)) * m
                x["profit_known"] = True
            elif (r.get("sales_qty") or 0) or (r.get("returns_qty") or 0):
                x["profit_partial"] = True
        elif inside(r["day"], prev):
            row(r["nm_id"])["prev_orders_sum"] += r.get("orders_sum") or 0
    for a in ads:
        if inside(a["day"], cur):
            x = row(a["nm_id"])
            x["ad_spend"] += a.get("spend") or 0
            x["ad_orders"] += a.get("orders") or 0
            x["profit"] -= a.get("spend") or 0  # как на общем экране: расход один раз, без зависимости от маржи
            x["profit_partial"] = x["profit_partial"] or margins.get(a["nm_id"]) is None
    for f in funnel:
        if inside(f["day"], cur):
            x = row(f["nm_id"])
            x["open_count"] += f.get("open_count") or 0
            x["cart_count"] += f.get("cart_count") or 0
            x["funnel_orders"] += f.get("order_count") or 0
    for nm in stocks:
        row(nm)
    days = (date.fromisoformat(cur[1]) - date.fromisoformat(cur[0])).days + 1
    out = []
    for nm, x in rows.items():
        st, inf = stocks.get(nm) or {}, info.get(nm) or {}
        per_day = x["orders_qty"] / days if days else 0
        qty = st.get("quantity")
        out.append({
            "nm_id": nm, "article": inf.get("article"), "abc": inf.get("abc"),
            "orders_qty": x["orders_qty"], "orders_sum": round(x["orders_sum"], 2),
            "orders_delta": _pct(x["orders_sum"], x["prev_orders_sum"]), "prev_orders_sum": round(x["prev_orders_sum"], 2),
            "sales_qty": x["sales_qty"], "returns_qty": x["returns_qty"],
            "buyout_pct": inf.get("buyout_pct"),
            "spp": round(100 - x["buyer_sum"] / x["price_sum"] * 100, 1) if x["price_sum"] else None,
            "avg_price": round(x["orders_sum"] / x["orders_qty"]) if x["orders_qty"] else None,
            "open_count": x["open_count"], "cart_conv": _ratio(x["cart_count"], x["open_count"]),
            "order_conv": _ratio(x["funnel_orders"], x["cart_count"]),
            "ad_spend": round(x["ad_spend"], 2), "ad_orders": x["ad_orders"],
            "drr": _ratio(x["ad_spend"], x["orders_sum"]) if ads_complete else None,
            "ad_partial": not ads_complete,
            "profit": round(x["profit"], 2) if (x["profit_known"] or x["ad_spend"]) else None,
            # доход неизвестен (нет маржи), известен только расход на рекламу: число — известная часть, не итог
            "profit_partial": bool(not ads_complete or x["profit_partial"] or (x["ad_spend"] and not x["profit_known"])),
            "stock": qty, "stock_wb": st.get("wb_quantity"), "stock_mp": st.get("mp_quantity"),
            "days_left": round(qty / per_day, 1) if qty is not None and per_day > 0 else None,
        })
    out.sort(key=lambda r: -r["orders_sum"])
    return [r for r in out if r["orders_qty"] or r["stock"] or r["ad_spend"] or r["sales_qty"]]


def heatmap(sales: list[dict], days: list[str], top: int = 20, info: Optional[dict] = None) -> dict:
    """Заказы «товар × день» для тепловой карты: самые продаваемые товары периода."""
    grid: dict[int, dict[str, int]] = {}
    for r in sales:
        if r["day"] in days:
            g = grid.setdefault(r["nm_id"], {})
            g[r["day"]] = g.get(r["day"], 0) + (r.get("orders_qty") or 0)
    best = sorted(grid, key=lambda nm: -sum(grid[nm].values()))[:top]
    return {"days": days, "rows": [{"nm_id": nm, "article": (info or {}).get(nm, {}).get("article"),
                                    "values": [grid[nm].get(d, 0) for d in days],
                                    "total": sum(grid[nm].values())} for nm in best]}


def regions(rows: list[dict], start: str, end: str) -> dict:
    """Заказы по федеральным округам и топ регионов за период."""
    okr: dict[str, dict] = {}
    reg: dict[str, int] = {}
    for r in rows:
        if not start <= r["day"] <= end:
            continue
        o = okr.setdefault(r["okrug"], {"okrug": r["okrug"], "orders_qty": 0, "orders_sum": 0.0, "fbs_qty": 0})
        o["orders_qty"] += r["orders_qty"]
        o["orders_sum"] += r["orders_sum"]
        o["fbs_qty"] += r["fbs_qty"]
        reg[r["region"]] = reg.get(r["region"], 0) + r["orders_qty"]
    total = sum(o["orders_qty"] for o in okr.values())
    out = sorted(okr.values(), key=lambda o: -o["orders_qty"])
    for o in out:
        o["share"] = _ratio(o["orders_qty"], total)
        o["fbs_share"] = _ratio(o["fbs_qty"], o["orders_qty"])
        o["orders_sum"] = round(o["orders_sum"], 2)
    return {"total": total, "okrugs": out,
            "top_regions": [{"region": k, "orders_qty": v, "share": _ratio(v, total)}
                            for k, v in sorted(reg.items(), key=lambda kv: -kv[1])[:10]]}


SPP_ALERT_PP = 3.0  # изменение СПП категории неделя к неделе, о котором стоит предупредить


def spp_by_subject(sales: list[dict], cur_days: list[str], prev_days: list[str]) -> list[dict]:
    """СПП по категориям (предметам WB): у каждой категории она своя и меняется по-своему.
    СПП = 1 − (заплатили покупатели / наша цена со скидкой), взвешенно по сумме заказов."""
    acc: dict[str, dict] = {}
    want_cur, want_prev = set(cur_days), set(prev_days)
    for r in sales:
        if not r.get("buyer_sum") or not r.get("orders_sum"):
            continue
        subj = r.get("subject") or "Без категории"
        x = acc.setdefault(subj, {"days": {}, "cur": [0.0, 0.0], "prev": [0.0, 0.0], "orders": 0})
        if r["day"] in want_cur:
            d = x["days"].setdefault(r["day"], [0.0, 0.0])
            d[0] += r["orders_sum"]; d[1] += r["buyer_sum"]
            x["cur"][0] += r["orders_sum"]; x["cur"][1] += r["buyer_sum"]
            x["orders"] += r.get("orders_qty") or 0
        elif r["day"] in want_prev:
            x["prev"][0] += r["orders_sum"]; x["prev"][1] += r["buyer_sum"]
    spp = lambda p: round(100 - p[1] / p[0] * 100, 1) if p[0] else None
    total = sum(x["orders"] for x in acc.values())
    out = []
    for subj, x in acc.items():
        cur, prev = spp(x["cur"]), spp(x["prev"])
        out.append({"subject": subj, "orders_qty": x["orders"], "share": _ratio(x["orders"], total), "spp": cur, "spp_prev": prev,
                    "delta": round(cur - prev, 1) if cur is not None and prev is not None else None,
                    "series": [spp(x["days"][d]) if d in x["days"] else None for d in cur_days]})
    return sorted([o for o in out if o["orders_qty"]], key=lambda o: -o["orders_qty"])


def spp_alerts(rows: list[dict]) -> list[str]:
    out = []
    for r in rows:
        if r["delta"] is not None and abs(r["delta"]) >= SPP_ALERT_PP:
            if r["delta"] < 0:
                out.append(f"СПП в категории «{r['subject']}» упала на {abs(r['delta']):g} п. п. (до {r['spp']:g} %): "
                           "цена для покупателя выросла при той же вашей цене — конверсия может просесть")
            else:
                out.append(f"СПП в категории «{r['subject']}» выросла на {r['delta']:g} п. п. (до {r['spp']:g} %): "
                           "покупателю дешевле — можно не снижать цену или поднять её без потери в цене для покупателя")
    return out
