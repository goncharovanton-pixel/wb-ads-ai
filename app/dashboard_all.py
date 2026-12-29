"""Общий дашборд: сводки магазинов (та же форма, что /sellers/{id}/dashboard) складываются в одну.
Суммы складываются, доли и средние (ДРР, СПП, CTR, средний чек, маржа) считаются заново из сумм — не
усредняются. Объекты товаров получают shop_id и shop, чтобы ссылки вели в нужный магазин. Чистая логика."""
from typing import Optional

from .dashboard import FUNNEL, METRICS, _pct, derived

PP = ("drr", "spp", "ctr", "cart_conv", "order_conv", "fbs_share")
DELTA = ("orders_qty", "orders_sum", "sales_qty", "sales_sum", "ad_spend", "profit", "avg_check", "cpc",
         "open_count", "cart_count", "returns_qty", "cancels")


def _sum(vals) -> Optional[float]:
    vals = [v for v in vals if v is not None]
    return round(sum(vals), 2) if vals else None


def _rows(series: list[list[dict]]) -> list[dict]:
    """Дни нескольких магазинов -> общие дни (по индексу: период у всех один)."""
    out = []
    for i in range(max((len(s) for s in series), default=0)):
        day = [s[i] for s in series if i < len(s)]
        row = {"day": day[0]["day"]}
        for m in METRICS:  # неизвестный день одного магазина — неизвестный общий день, а не провал графика
            vals = [r.get(m) for r in day]
            row[m] = None if m not in FUNNEL and any(v is None for v in vals) else _sum(vals)
        row["ad_spend_known"] = _sum(r.get("ad_spend_known") for r in day)
        row["ads_known"] = all(r.get("ads_known") for r in day)
        row["known"] = all(r.get("known") for r in day)
        row["funnel_known"] = all(r.get("funnel_known") for r in day)
        z = {m: row[m] if row[m] is not None else 0 for m in METRICS}
        if row["known"]:
            row.update(derived(z, row["funnel_known"]))
        else:
            row.update({k: None for k in derived({m: 0 for m in METRICS})})
        out.append(row)
    return out


def _totals(ts: list[dict]) -> dict:
    t = {m: _sum(x.get(m) for x in ts) for m in METRICS}
    for m in ("sales_qty", "sales_sum", "returns_qty"):  # выкупы части магазинов неизвестны — общих нет
        if any(x.get(m) is None for x in ts):
            t[m] = None
    t["ad_spend_known"] = _sum(x.get("ad_spend_known") for x in ts)
    t["funnel_days"] = min((x.get("funnel_days") or 0 for x in ts), default=0)
    z = {m: t[m] if t[m] is not None else 0 for m in METRICS}
    t.update(derived(z, t["funnel_days"] > 0))
    t["avg_check"] = round(z["orders_sum"] / z["orders_qty"]) if z["orders_qty"] else None
    t["buyout_pct"] = round((z["sales_qty"] - z["returns_qty"]) / z["sales_qty"] * 100, 1) if z["sales_qty"] else None
    t["ads_known"] = all(x.get("ads_known", True) for x in ts)
    t["known"] = all(x.get("known", True) for x in ts)
    t["funnel_partial"] = any(x.get("funnel_partial") for x in ts)
    if not (t["ads_known"] and t["known"]):
        t["drr"] = None
    if any(x.get("profit") is None for x in ts):  # прибыль части магазинов неизвестна — общей нет
        t["profit"] = None
    return t


def usable(shop: dict, d: dict) -> Optional[str]:
    """Почему магазин нельзя сложить с остальными (None — можно)."""
    if shop.get("currency") not in (None, "RUB"):
        return f"заказы в {shop['currency']}: с рублями не складываем"
    if not d or not d.get("totals"):
        return "сводка не собрана"
    if d["totals"].get("orders_sum") is None:
        return "заказы ещё не загружены"
    return None


def known_ad_spend(shop: dict, d: Optional[dict]) -> Optional[float]:
    """Известная часть расхода на рекламу магазина за период в рублях — одно определение для главной, общего
    дашборда и /api/summary. От заказов не зависит: магазин без отчёта о заказах расход не теряет.
    Другая валюта не складывается; None — неизвестно, а не ноль."""
    if shop.get("currency") not in (None, "RUB") or not d or not d.get("totals"):
        return None
    return d["totals"].get("ad_spend_known", d["totals"].get("ad_spend"))


def _finance(fs: list[dict]) -> dict:
    fs = [f for f in fs if f]
    if not fs:
        return {}
    s = lambda k: _sum(f.get(k) for f in fs)
    out = {k: s(k) for k in ("revenue", "for_pay", "wb_fee", "commission_rub", "spp_rub", "logistics", "storage",
                             "penalty", "deduction", "cogs", "profit", "tax", "net_qty")}
    rev, net = out["revenue"] or 0, out["net_qty"] or 0
    out["wb_fee_pct"] = round(out["wb_fee"] / rev * 100, 1) if rev and out["wb_fee"] is not None else None
    # ставка и СПП: база (цена до СПП) = комиссия / ставка — восстанавливаем по магазинам, где разбор есть
    with_rate = [f for f in fs if f.get("commission_rate_pct")]
    if with_rate and len(with_rate) == len(fs):
        base = sum(f["commission_rub"] / (f["commission_rate_pct"] / 100) for f in with_rate)
        out["commission_rate_pct"] = round(out["commission_rub"] / base * 100, 1) if base else None
        out["spp_pct"] = round(out["spp_rub"] / base * 100, 1) if base and out["spp_rub"] is not None else None
    else:
        out["commission_rate_pct"] = out["commission_rub"] = out["spp_rub"] = out["spp_pct"] = None
    out["logistics_unit"] = round(out["logistics"] / net, 1) if net and out["logistics"] is not None else None
    out["penalty_pct"] = round(out["penalty"] / rev * 100, 3) if rev and out["penalty"] else None
    out["margin_pct"] = round(out["profit"] / rev * 100, 1) if rev and out["profit"] is not None else None
    labels = {f.get("tax_label") for f in fs if f.get("tax_label")}
    out["tax_label"] = labels.pop() if len(labels) == 1 else ("по режимам магазинов" if labels else None)
    out["tax_pct_revenue"] = round(out["tax"] / rev * 100, 1) if rev and out["tax"] is not None else None
    pbt = (out["profit"] or 0) + (out["tax"] or 0)
    out["tax_pct_profit"] = round(out["tax"] / pbt * 100, 1) if pbt > 0 and out["tax"] is not None else None
    out["roi"] = round(out["profit"] / out["cogs"] * 100, 1) if out["cogs"] and all(f.get("roi") is not None for f in fs) else None
    return out


def _ads_only(aside: list[tuple[dict, dict]], excluded: list[dict]) -> dict:
    """Заказы не загружены ни у одного магазина, а расход на рекламу частью известен. Отдаём только известную
    часть расхода (итог и по дням); всё остальное неизвестно (None), а не ноль: без разделов о товарах и остатках,
    чтобы экран не делал по ним выводов."""
    d0 = aside[0][1]

    def rows(side):
        out = []
        for i, row in enumerate(d0[side]):
            v = _sum(d[side][i].get("ad_spend_known") for _, d in aside)
            out.append({**dict.fromkeys(row), "day": row["day"], "ad_spend": v, "ad_spend_known": v,
                        "known": False, "ads_known": False, "funnel_known": False})
        return out

    known = _sum(known_ad_spend(s, d) for s, d in aside)
    totals = {**dict.fromkeys(d0["totals"]), "ad_spend": known, "ad_spend_known": known, "known": False, "ads_known": False}
    return {"ads_only": True, "days": d0["days"], "from": d0["from"], "to": d0["to"],
            "current": rows("current"), "previous": rows("previous"), "totals": totals,
            "prev_totals": dict.fromkeys(totals), "delta": dict.fromkeys((*DELTA, *PP)),
            "profit_incomplete": True, "excluded": excluded,
            "gaps": {k: "; ".join(f"[{s['name']}] {g}" for s, d in aside if (g := (d.get("gaps") or {}).get(k)))
                     for k in ("sales", "ads")}}


def merge(parts: list[tuple[dict, dict]]) -> dict:
    """parts: [(магазин {id, name}, сводка магазина)] -> общая сводка той же формы."""
    excluded = [{"id": s["id"], "name": s["name"], "reason": why} for s, d in parts if (why := usable(s, d))]
    # расход на рекламу магазинов, не вошедших из-за заказов, не теряется: он часть известной суммы
    aside = [(s, d) for s, d in parts if usable(s, d) and known_ad_spend(s, d) is not None]
    parts = [(s, d) for s, d in parts if not usable(s, d)]
    if not parts:
        if aside:
            return _ads_only(aside, excluded)
        return {"excluded": excluded} if excluded else {}
    many = len(parts) > 1
    tag = (lambda s, x: f"[{s['name']}] {x}") if many else (lambda s, x: x)
    d0 = parts[0][1]
    out = {"days": d0["days"], "from": d0["from"], "to": d0["to"],
           "current": _rows([d["current"] for _, d in parts]), "previous": _rows([d["previous"] for _, d in parts])}
    out["totals"] = _totals([d["totals"] for _, d in parts])
    for s, d in aside:
        out["totals"]["ad_spend_known"] = _sum((out["totals"]["ad_spend_known"], known_ad_spend(s, d)))
        for side in ("current", "previous"):
            for row, extra in zip(out[side], d[side]):
                row["ad_spend_known"] = _sum((row["ad_spend_known"], extra.get("ad_spend_known")))
    if aside:  # расход вошедших магазинов без остальных не выдаём за общий (например, 0 при известных 500)
        for row in (*out["current"], *out["previous"], out["totals"]):
            row["ad_spend"] = row["ad_spend_known"]
    if excluded:  # охват не всех магазинов: суммы — только известная часть, общей доли нет
        for row in (*out["current"], *out["previous"], out["totals"]):
            row["known"] = row["ads_known"] = False
            row["drr"] = None
    if any(d["prev_totals"].get("orders_sum") is None for _, d in parts):
        out["prev_totals"] = {k: None for k in out["totals"]}
    else:
        out["prev_totals"] = _totals([d["prev_totals"] for _, d in parts])
        if any(d["prev_totals"].get("ad_spend") is None for _, d in parts):
            for k in ("ad_spend", "ad_spend_known", "drr", "profit", "ctr", "cpc"):
                out["prev_totals"][k] = None
    t, tp = out["totals"], out["prev_totals"]
    out["excluded"] = excluded
    out["gaps"] = {k: "; ".join(tag(s, g) for s, d in parts if (g := (d.get("gaps") or {}).get(k))) for k in ("sales", "ads")}
    if excluded or not t["known"]:  # охват неполный: динамика части магазинов выглядела бы общей
        tp = out["prev_totals"] = {k: None for k in t}
    elif not t["ads_known"]:
        tp = out["prev_totals"] = {**tp, **{k: None for k in ("ad_spend", "ad_spend_known", "drr", "profit", "ctr", "cpc")}}
    out["profit_incomplete"] = bool(excluded) or any(d.get("profit_incomplete") for _, d in parts)
    out["ad_spend_unknown_margin"] = round(sum(d.get("ad_spend_unknown_margin") or 0 for _, d in parts), 2)
    out["delta"] = {k: _pct(t.get(k), tp.get(k)) for k in DELTA}
    for k in PP:
        out["delta"][k] = round(t[k] - tp[k], 1) if t.get(k) is not None and tp.get(k) is not None else None
    if t.get("funnel_partial"):
        for k in ("open_count", "cart_count", "cart_conv", "order_conv"):
            out["delta"][k] = None
    sales = [(d["totals"].get("sales_sum") or 0, d.get("profit_coverage_pct")) for _, d in parts]
    total_sales = sum(v for v, _ in sales)
    out["profit_coverage_pct"] = round(sum(v * (c or 0) for v, c in sales) / total_sales) if total_sales else None

    def own(s, rows):
        return [{**r, "shop_id": s["id"], "shop": s["name"]} for r in rows or []]
    out["products"] = sorted([p for s, d in parts for p in own(s, d.get("products"))], key=lambda p: -(p.get("orders_sum") or 0))
    subj = [{**x, "subject": tag(s, x["subject"]) if many else x["subject"]} for s, d in parts for x in d.get("spp_subjects") or []]
    total_q = sum(x["orders_qty"] or 0 for x in subj)
    for x in subj:
        x["share"] = round((x["orders_qty"] or 0) / total_q * 100, 1) if total_q else None
    out["spp_subjects"] = sorted(subj, key=lambda x: -(x["orders_qty"] or 0))
    hm_rows = [r for s, d in parts for r in own(s, (d.get("heatmap") or {}).get("rows"))]
    out["heatmap"] = {"days": (d0.get("heatmap") or {}).get("days") or [],
                      "rows": sorted(hm_rows, key=lambda r: -(r.get("total") or 0))[:20]}
    okr: dict[str, dict] = {}
    reg: dict[str, int] = {}
    for _, d in parts:
        for o in (d.get("regions") or {}).get("okrugs") or []:
            x = okr.setdefault(o["okrug"], {"okrug": o["okrug"], "orders_qty": 0, "orders_sum": 0.0, "fbs_qty": 0})
            for k in ("orders_qty", "orders_sum", "fbs_qty"):
                x[k] += o.get(k) or 0
        for r in (d.get("regions") or {}).get("top_regions") or []:
            reg[r["region"]] = reg.get(r["region"], 0) + (r.get("orders_qty") or 0)
    total_r = sum(x["orders_qty"] for x in okr.values())
    for x in okr.values():
        x["share"] = round(x["orders_qty"] / total_r * 100, 1) if total_r else None
        x["fbs_share"] = round(x["fbs_qty"] / x["orders_qty"] * 100, 1) if x["orders_qty"] else None
    out["regions"] = {"total": total_r, "okrugs": sorted(okr.values(), key=lambda x: -x["orders_qty"]),
                      "top_regions": [{"region": k, "orders_qty": v, "share": round(v / total_r * 100, 1) if total_r else None}
                                      for k, v in sorted(reg.items(), key=lambda kv: -kv[1])[:10]]}
    st = [d.get("stock") or {} for _, d in parts]
    out["stock"] = {k: _sum(x.get(k) for x in st) or 0 for k in ("total", "wb", "mp")}
    out["stock"]["retail_value"] = None if any(x.get("total") and x.get("retail_value") is None for x in st) else _sum(x.get("retail_value") for x in st) or 0
    cv = [x.get("cost_value") for x in st if x.get("cost_value") is not None]
    out["stock"]["cost_value"] = round(sum(cv), 2) if cv else None
    out["stock"]["cost_covered"] = sum(x.get("cost_covered") or 0 for x in st)
    out["alerts"] = [tag(s, a) for s, d in parts for a in d.get("alerts") or []]
    for k in ("stock_total", "out_of_stock", "missing_cost"):
        out[k] = sum(d.get(k) or 0 for _, d in parts)
    out["low_stock"] = sorted([r for s, d in parts for r in own(s, d.get("low_stock"))], key=lambda r: r["days_left"])[:8]
    if any("structure" in d for _, d in parts):
        rows: dict[str, dict] = {}
        rev = 0.0
        for _, d in parts:
            sd = d.get("structure") or {}
            rev += sd.get("revenue") or 0
            for r in sd.get("rows") or []:
                x = rows.setdefault(r["key"], {"key": r["key"], "label": r["label"], "value": 0.0})
                x["value"] += r.get("value") or 0
        for x in rows.values():
            x["value"] = round(x["value"], 2)
            x["pct"] = round(x["value"] / rev * 100, 1) if rev else None
        out["structure"] = {"revenue": round(rev, 2), "rows": list(rows.values()),
                            "deduction_ads": sum((d.get("structure") or {}).get("deduction_ads") or 0 for _, d in parts),
                            "deduction_loan": sum((d.get("structure") or {}).get("deduction_loan") or 0 for _, d in parts)}
        fp = [d.get("finance_period") for _, d in parts if d.get("finance_period")]
        out["finance_period"] = {"days": d0["days"], "from": min(f["from"] for f in fp), "to": max(f["to"] for f in fp),
                                 "last_report_day": min((f.get("last_report_day") for f in fp if f.get("last_report_day")), default=None)} if fp else None
        out["finance"] = _finance([d.get("finance") for _, d in parts])
        tops = [p for s, d in parts for p in own(s, d.get("top_profit"))]
        worst = [p for s, d in parts for p in own(s, d.get("worst_profit"))]
        out["top_profit"] = sorted(tops, key=lambda p: -(p.get("profit") or 0))[:5]
        out["worst_profit"] = sorted(worst, key=lambda p: p.get("profit") or 0)[:5]
    return out
