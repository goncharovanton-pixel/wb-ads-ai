"""Разбор ответов WB API в плоские структуры. Без сети, покрыто тестами.

Форматы ответов WB меняет часто, поэтому всё читается через .get с запасными ключами.
"""
from typing import Any


def campaign_ids(payload: dict, statuses=(9, 11)) -> list[int]:
    """Ответ /adv/v1/promotion/count -> ID кампаний в нужных статусах (9 активна, 11 пауза)."""
    ids = []
    for group in (payload or {}).get("adverts") or []:
        if group.get("status") in statuses:
            ids += [a["advertId"] for a in group.get("advert_list") or [] if "advertId" in a]
    return ids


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
            "nm_id": nm, "day": day, "article": r.get("supplierArticle"), "orders_qty": 0,
            "orders_sum": 0.0, "cancels": 0, "sales_qty": 0, "sales_sum": 0.0, "returns_qty": 0})

    for r in orders or []:
        x = row(r)
        if x is None:
            continue
        x["orders_qty"] += 1
        x["orders_sum"] += r.get("priceWithDisc") or 0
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


def ad_days(payload: Any) -> dict[tuple[int, str], float]:
    """Ответ /adv/v3/fullstats -> {(nm_id, день): расход}."""
    out: dict[tuple[int, str], float] = {}
    for adv in payload or []:
        for day in adv.get("days") or []:
            d = str(day.get("date") or "")[:10]
            if len(d) != 10:
                continue
            for app in day.get("apps") or []:
                for nm in app.get("nms") or app.get("nm") or []:
                    if nm.get("nmId") is not None:
                        key = (nm["nmId"], d)
                        out[key] = out.get(key, 0.0) + (nm.get("sum") or 0)
    return out
