"""Разбор ответов WB API в плоские структуры. Без сети, покрыто тестами.

Форматы ответов WB меняет часто, поэтому всё читается через .get с запасными ключами.
"""
from typing import Any


def campaign_statuses(payload: dict, statuses=(9, 11)) -> dict[int, int]:
    """Ответ /adv/v1/promotion/count -> {ID кампании: статус} для нужных статусов (9 активна, 11 пауза)."""
    out = {}
    for group in (payload or {}).get("adverts") or []:
        if group.get("status") in statuses:
            for a in group.get("advert_list") or []:
                if "advertId" in a:
                    out[a["advertId"]] = group["status"]
    return out


def campaign_ids(payload: dict, statuses=(9, 11)) -> list[int]:
    """Ответ /adv/v1/promotion/count -> ID кампаний в нужных статусах (9 активна, 11 пауза)."""
    ids = []
    for group in (payload or {}).get("adverts") or []:
        if group.get("status") in statuses:
            ids += [a["advertId"] for a in group.get("advert_list") or [] if "advertId" in a]
    return ids


def finished_campaigns(payload: dict, since: str) -> list[int]:
    """Завершённые кампании (статус 7), которые менялись не раньше since: их расход ещё в отчётном окне.
    Если WB не прислал дату изменения, кампанию берём — лишний запрос лучше потерянных денег."""
    ids = []
    for group in (payload or {}).get("adverts") or []:
        if group.get("status") == 7:
            for a in group.get("advert_list") or []:
                changed = str(a.get("changeTime") or "")[:10]
                if "advertId" in a and (len(changed) != 10 or changed >= since):
                    ids.append(a["advertId"])
    return sorted(ids)


def adverts(payload: Any) -> list[dict]:
    """Ответ /adv/v0/auction/adverts -> строки «кампания × товар × зона показа»."""
    rows = []
    items = payload.get("adverts") if isinstance(payload, dict) else payload
    for adv in items or []:
        cfg = adv.get("settings") or {}
        bid_type = adv.get("bid_type") or "manual"
        zones = cfg.get("placements") or {}
        for nm in adv.get("nm_settings") or []:
            bids = nm.get("bids_kopecks") or {}
            if bid_type == "unified":
                pairs = [("combined", bids.get("search") or bids.get("combined") or 0)]
            else:
                pairs = [(z, bids.get(z) or 0) for z in ("search", "recommendations")
                         if zones.get(z, True)]
            for placement, kopecks in pairs:
                rows.append({
                    "advert_id": adv.get("id"),
                    "name": cfg.get("name") or "",
                    "status": adv.get("status"),
                    "bid_type": bid_type,
                    "payment_type": cfg.get("payment_type") or "cpm",
                    "nm_id": nm.get("nm_id"),
                    "placement": placement,
                    "bid": kopecks / 100.0,
                })
    return rows


def fullstats(payload: Any, today: str = "", since: str = "") -> dict[tuple[int, int], dict]:
    """Ответ /adv/v3/fullstats -> {(advert_id, nm_id): суммы за период}.

    today (YYYY-MM-DD) — чтобы отдельно посчитать расход за сегодня для дневного бюджета.
    since (YYYY-MM-DD) — учитывать только дни с этой даты (окно статистики движка).
    """
    out: dict[tuple[int, int], dict] = {}
    for adv in payload or []:
        aid = adv.get("advertId")
        for day in adv.get("days") or []:
            if since and str(day.get("date") or "")[:10] < since:
                continue
            for app in day.get("apps") or []:
                for nm in app.get("nms") or app.get("nm") or []:
                    row = out.setdefault((aid, nm.get("nmId")), {
                        "views": 0, "clicks": 0, "orders": 0, "spend": 0.0, "revenue": 0.0,
                        "spend_today": 0.0})
                    row["views"] += nm.get("views") or 0
                    row["clicks"] += nm.get("clicks") or 0
                    row["orders"] += nm.get("orders") or 0
                    row["spend"] += nm.get("sum") or 0
                    row["revenue"] += nm.get("sum_price") or 0
                    if today and str(day.get("date") or "")[:10] == today:
                        row["spend_today"] += nm.get("sum") or 0
    return out


def min_bids(payload: dict) -> dict[tuple[int, str], float]:
    """Ответ /api/advert/v1/bids/min -> {(nm_id, зона): минимальная ставка в ₽}."""
    out = {}
    for nm in (payload or {}).get("bids") or []:
        for b in nm.get("bids") or []:
            zone = b.get("type") or ""
            if zone == "recommendation":
                zone = "recommendations"
            out[(nm.get("nm_id"), zone)] = (b.get("value") or 0) / 100.0
    return out


def cluster_stats(payloads: Any) -> list[dict]:
    """Ответы /adv/v0/normquery/stats -> строки по кластерам."""
    out = []
    for payload in payloads or []:
        groups = payload.get("stats") or payload.get("items") or [] if isinstance(payload, dict) else payload
        for group in groups or []:
            for q in group.get("stats") or group.get("norm_queries") or []:
                name = q.get("norm_query")
                if not name:
                    continue
                views, cpm = q.get("views") or 0, q.get("cpm") or 0
                spend = q.get("spend")
                if spend is None:
                    spend = q.get("sum")
                if spend is None:  # расхода в ответе нет — восстанавливаем из CPM
                    spend = views * cpm / 1000.0
                out.append({
                    "advert_id": group.get("advert_id"), "nm_id": group.get("nm_id"),
                    "norm_query": name, "views": views, "clicks": q.get("clicks") or 0,
                    "atbs": q.get("atbs") or 0, "orders": q.get("orders") or 0,
                    "spend": float(spend), "avg_pos": q.get("avg_pos")})
    return out


def minus_phrases(payload: Any, advert_id: int, nm_id: int):
    """Ответ /adv/v0/normquery/get-minus -> список минус-фраз товара в кампании.

    Возвращает None, если формат ответа не распознан: тогда менять минус-фразы нельзя,
    иначе можно стереть существующие.
    """
    if not isinstance(payload, dict) or "items" not in payload:
        return None
    for item in payload.get("items") or []:
        if item.get("advert_id") == advert_id and item.get("nm_id") == nm_id:
            return list(item.get("norm_queries") or [])
    return None  # записи о товаре нет: считать список пустым небезопасно


def sales_days(orders: Any, sales: Any) -> list[dict]:
    """Ответы /supplier/orders и /supplier/sales -> строки «товар × день»."""
    out: dict[tuple[int, str], dict] = {}

    def row(r):
        nm, day = r.get("nmId"), str(r.get("date") or "")[:10]
        if nm is None or len(day) != 10:
            return None
        return out.setdefault((nm, day), {
            "nm_id": nm, "day": day, "article": r.get("supplierArticle"), "subject": r.get("subject"), "orders_qty": 0,
            "orders_sum": 0.0, "cancels": 0, "sales_qty": 0, "sales_sum": 0.0, "returns_qty": 0,
            "buyer_sum": 0.0, "fbs_qty": 0})

    for r in orders or []:
        x = row(r)
        if x is None:
            continue
        x["subject"] = x["subject"] or r.get("subject")
        x["orders_qty"] += 1
        x["orders_sum"] += r.get("priceWithDisc") or 0
        x["buyer_sum"] += r.get("finishedPrice") or 0  # цена для покупателя после СПП
        if _is_fbs(r):
            x["fbs_qty"] += 1
        if r.get("isCancel"):
            x["cancels"] += 1
    for r in sales or []:
        x = row(r)
        if x is None:
            continue
        if str(r.get("saleID") or "").startswith("R"):  # R — возврат, S — продажа
            x["returns_qty"] += 1
        else:
            x["sales_qty"] += 1
            x["sales_sum"] += r.get("forPay") or 0
    return list(out.values())


def _is_fbs(order: dict) -> bool:
    return str(order.get("warehouseType") or "").lower().startswith("склад продавца")


def region_days(orders: Any) -> list[dict]:
    """Заказы -> строки «товар × день × регион покупателя». Отменённые не считаются."""
    out: dict[tuple, dict] = {}
    for r in orders or []:
        nm, day = r.get("nmId"), str(r.get("date") or "")[:10]
        if nm is None or len(day) != 10 or r.get("isCancel"):
            continue
        okrug = (r.get("oblastOkrugName") or "").strip() or ("Другие страны" if (r.get("countryName") or "Россия") != "Россия" else "Не указан")
        region = (r.get("regionName") or "").strip() or "Не указан"
        x = out.setdefault((nm, day, okrug, region), {"nm_id": nm, "day": day, "okrug": okrug, "region": region,
                                                      "orders_qty": 0, "orders_sum": 0.0, "fbs_qty": 0})
        x["orders_qty"] += 1
        x["orders_sum"] += r.get("priceWithDisc") or 0
        x["fbs_qty"] += _is_fbs(r)
    return list(out.values())


def funnel_history(payload: Any) -> list[dict]:
    """Ответ sales-funnel/products/history -> строки «товар × день»."""
    out = []
    for p in payload or []:
        nm = (p.get("product") or {}).get("nmId")
        if nm is None:
            continue
        for h in p.get("history") or []:
            day = str(h.get("date") or "")[:10]
            if len(day) != 10:
                continue
            out.append({"nm_id": nm, "day": day, "open_count": h.get("openCount") or 0,
                        "cart_count": h.get("cartCount") or 0, "order_count": h.get("orderCount") or 0,
                        "order_sum": h.get("orderSum") or 0, "buyout_count": h.get("buyoutCount") or 0,
                        "buyout_sum": h.get("buyoutSum") or 0, "wishlist": h.get("addToWishlistCount") or 0})
    return out


def funnel_products(payload: Any) -> dict[int, dict]:
    """Ответ sales-funnel/products -> {nm_id: {article, title, subject, wb, mp, balance_sum, rating, localization}}.
    Остатки здесь — и на складах WB, и на складе продавца (FBS), в отличие от stocks-report."""
    data = payload.get("data") if isinstance(payload, dict) else None
    out = {}
    for p in (data or {}).get("products") or []:
        prod = p.get("product") or {}
        nm = prod.get("nmId")
        if nm is None:
            continue
        st = prod.get("stocks") or {}
        sel = (p.get("statistic") or {}).get("selected") or {}
        out[nm] = {"article": prod.get("vendorCode"), "title": prod.get("title"), "subject": prod.get("subjectName"),
                   "wb": st.get("wb") or 0, "mp": st.get("mp") or 0, "balance_sum": st.get("balanceSum"),
                   "rating": prod.get("feedbackRating"), "localization": sel.get("localizationPercent")}
    return out


def _cur(v):
    """{"current": x, "dynamics": y} -> x; голое число — как есть."""
    return v.get("current") if isinstance(v, dict) else v


def item_rating(items: Any) -> dict[int, dict]:
    """Ответ analytics/v2/item-rating (items) -> {nm_id: {rating, feedback_rating, feedbacks, rating_percentile, shadowed}}.
    feedbacks — оценок за запрошенный период (берём год)."""
    out = {}
    for it in items or []:
        nm = it.get("nmId")
        if nm is None:
            continue
        fr = it.get("feedbackRating")
        out[nm] = {"rating": it.get("rating"), "feedback_rating": _cur(fr),
                   "rating_percentile": fr.get("percentile") if isinstance(fr, dict) else None,
                   "feedbacks": _cur(it.get("feedbackCount")), "shadowed": it.get("isShadowed")}
    return out


def search_items(products: Any) -> dict[int, dict]:
    """Ответ search-report/table/details (products) -> {nm_id: позиция, видимость, переходы, корзины, заказы из поиска}."""
    out = {}
    for p in products or []:
        nm = p.get("nmId")
        if nm is None:
            continue
        out[nm] = {"position": _cur(p.get("avgPosition")), "visibility": _cur(p.get("visibility")),
                   "search_opens": _cur(p.get("openCard")), "search_carts": _cur(p.get("addToCart")),
                   "search_orders": _cur(p.get("orders")), "advertised": p.get("isAdvertised")}
        if not out[nm]["position"]:  # 0 — товара не было в выдаче за день
            out[nm]["position"] = None
    return out


def stocks(payload: Any) -> dict[int, dict]:
    """Строки остатков (stocks-report/wb-warehouses, раньше /supplier/stocks) ->
    {nm_id: остаток по всем складам}. Имена полей нового отчёта не подтверждены, поэтому с запасом."""
    out: dict[int, dict] = {}
    for r in payload or []:
        nm = r.get("nmId", r.get("nmID", r.get("nm_id")))
        if nm is None:
            continue
        x = out.setdefault(nm, {"quantity": 0, "in_way": 0,
                                "article": r.get("supplierArticle") or r.get("vendorCode"),
                                "subject": r.get("subject") or r.get("subjectName")})
        x["article"] = x["article"] or r.get("supplierArticle") or r.get("vendorCode")
        x["quantity"] += r.get("quantity", r.get("quantityFull", r.get("stockCount"))) or 0
        x["in_way"] += r.get("inWayToClient", r.get("in_way_to_client")) or 0
    return out


AD_DAY_FIELDS = {"spend": "sum", "views": "views", "clicks": "clicks", "orders": "orders", "atbs": "atbs",
                 "order_sum": "sum_price"}


def ad_days(payload: Any) -> dict[tuple[int, str], dict]:
    """Ответ /adv/v3/fullstats -> {(nm_id, день): {spend, views, clicks, orders, atbs, order_sum}}."""
    out: dict[tuple[int, str], dict] = {}
    for adv in payload or []:
        for day in adv.get("days") or []:
            d = str(day.get("date") or "")[:10]
            if len(d) != 10:
                continue
            for app in day.get("apps") or []:
                for nm in app.get("nms") or app.get("nm") or []:
                    if nm.get("nmId") is not None:
                        x = out.setdefault((nm["nmId"], d), {k: 0 for k in AD_DAY_FIELDS})
                        for k, src in AD_DAY_FIELDS.items():
                            x[k] += nm.get(src) or 0
    return out


def ad_confirmed_days(payload: Any) -> set[tuple[str, int]]:
    """{(день, advert_id)}, за которые ответ /adv/v3/fullstats прислал запись дня (пусть и с нулями).
    Кампания в ответе без записи дня этот день не подтверждает."""
    out = set()
    for adv in payload or []:
        if adv.get("advertId") is None:
            continue
        for day in adv.get("days") or []:
            d = str(day.get("date") or "")[:10]
            if len(d) == 10:
                out.add((d, int(adv["advertId"])))
    return out


def ad_campaign_days(payload: Any) -> dict[tuple[int, int, str], dict]:
    """Ответ /adv/v3/fullstats -> {(advert_id, nm_id, день): {spend, views, clicks, orders, atbs, order_sum}}.
    Только то, что реально пришло: кампании и дни, которых нет в ответе, в результат не попадают."""
    out: dict[tuple[int, int, str], dict] = {}
    for adv in payload or []:
        aid = adv.get("advertId")
        if aid is None:
            continue
        for day in adv.get("days") or []:
            d = str(day.get("date") or "")[:10]
            if len(d) != 10:
                continue
            for app in day.get("apps") or []:
                for nm in app.get("nms") or app.get("nm") or []:
                    if nm.get("nmId") is not None:
                        x = out.setdefault((int(aid), nm["nmId"], d), {k: 0 for k in AD_DAY_FIELDS})
                        for k, src in AD_DAY_FIELDS.items():
                            x[k] += nm.get(src) or 0
    return out
