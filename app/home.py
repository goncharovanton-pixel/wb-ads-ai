"""«Мой бизнес сегодня»: общий итог, площадки, проблемы и гипотезы. Чистая логика, без базы и сети.

Правила, ради которых модуль отдельный:
- «не загружено» никогда не превращается в ноль; неполный охват помечается, долей и динамики по нему нет;
- валюты не складываются; ДРР — только когда известен расход всех магазинов, чьи заказы в знаменателе;
- расход не называется убытком: убыток — только расчётная прибыль ниже нуля при известной марже;
- проблема об отсутствии заказов ставится лишь по полному отчёту, иначе это проблема данных."""
import math
from typing import Optional

from .dashboard import _pct, _ratio
from .dashboard_all import usable

PLATFORMS = {"wb": "Wildberries", "ozon": "Ozon"}
SHORT = {"wb": "WB", "ozon": "Ozon"}
MIN_SPEND = 500.0      # расход без заказов меньше — ещё не повод разбирать кампанию
LOW_DAYS = 7.0         # товар закончится раньше — риск дефицита
COVER_DAYS = 14        # на столько дней вперёд считаем заказы под риском
DROP_PCT = -30.0       # падение заказов товара, о котором стоит сказать
DROP_MIN_SUM = 3000.0


def rub(v: float) -> str:
    return f"{v:,.0f}".replace(",", "\u00a0") + "\u00a0₽"


def plural(n: int, one: str, few: str, many: str) -> str:
    k = abs(n) % 100
    if 11 <= k <= 14:
        return many
    return one if k % 10 == 1 else few if 2 <= k % 10 <= 4 else many


def _cap(s: str) -> str:
    return s[:1].upper() + s[1:]


def count(n: int, one: str, few: str, many: str) -> str:
    return f"{n:,}".replace(",", "\u00a0") + " " + plural(n, one, few, many)


def total(shops: list[dict]) -> dict:
    """shops: [{id, name, platform, currency, d — сводка магазина или None, ads_note}] -> общий итог."""
    excluded, inside = [], []
    for s in shops:
        why = usable(s, s["d"])
        if why:
            excluded.append({"id": s["id"], "name": s["name"], "platform": s["platform"], "reason": why})
        else:
            inside.append(s)
    partial = [{"id": s["id"], "name": s["name"], "platform": s["platform"], "reason": (s["d"].get("gaps") or {}).get("sales") or "часть дней не загружена"}
               for s in inside if not s["d"]["totals"]["known"]]
    out = {"shops_total": len(shops), "shops_in": len(inside), "excluded": excluded, "partial": partial,
           "complete": bool(inside) and not excluded and not partial}
    val = lambda k: round(sum(s["d"]["totals"].get(k) or 0 for s in inside), 2) if inside else None  # noqa: E731
    out["orders_sum"], out["orders_qty"], out["sales_qty"] = val("orders_sum"), val("orders_qty"), val("sales_qty")
    prevs = [s["d"]["prev_totals"].get("orders_sum") for s in inside]
    prev_ok = out["complete"] and all(v is not None for v in prevs)
    out["prev_orders_sum"] = round(sum(prevs), 2) if prev_ok else None
    out["delta_pct"] = _pct(out["orders_sum"], out["prev_orders_sum"])
    out["delta_note"] = None if out["delta_pct"] is not None else (
        "сравнения нет: охват неполный" if not out["complete"] else
        "сравнения нет: данных за прошлый период не хватает" if not prev_ok else "в прошлом периоде заказов не было")
    # реклама: расход известен полностью только у магазинов с полным отчётом
    no_ads = [s for s in inside if not s["d"]["totals"]["ads_known"]]
    known_spend = [s["d"]["totals"]["ad_spend"] for s in inside if s["d"]["totals"].get("ad_spend") is not None]
    out["ad_spend"] = round(sum(known_spend), 2) if known_spend else None
    out["ads_complete"] = bool(inside) and not excluded and not no_ads
    out["drr"] = _ratio(out["ad_spend"], out["orders_sum"]) if out["complete"] and out["ads_complete"] else None
    out["drr_note"] = None
    if out["drr"] is None:
        alone = lambda s: sum(x["platform"] == s["platform"] for x in shops) == 1  # noqa: E731
        out["drr_note"] = "; ".join(("" if alone(s) else f"«{s['name']}»: ") + (s.get("ads_note") or "отчёт о рекламе неполный") for s in no_ads) if no_ads else (
            "заказов нет — делить не на что" if out["complete"] and not out["orders_sum"] else "охват заказов неполный")
    return out


def platforms(shops: list[dict]) -> list[dict]:
    """Строки площадок. Доли — на единой шкале и только при полных данных всех магазинов."""
    whole = total(shops)
    out = []
    for p in PLATFORMS:
        mine = [s for s in shops if s["platform"] == p]
        if not mine:
            continue
        t = total(mine)
        out.append({"platform": p, "name": PLATFORMS[p], "short": SHORT[p], "shops": len(mine), **t,
                    "share_pct": _ratio(t["orders_sum"], whole["orders_sum"]) if whole["complete"] and whole["orders_sum"] else None})
    return out


def daily(shops: list[dict]) -> list[dict]:
    """Дни общего графика. День, который неизвестен хотя бы у одного вошедшего магазина, — пропуск (None)."""
    inside = [s for s in shops if not usable(s, s["d"])]
    if not inside:
        return []
    out = []
    for i, row in enumerate(inside[0]["d"]["current"]):
        def at(side, key="orders_sum", rows=inside):
            vals = [s["d"][side][i].get(key) for s in rows]
            return None if any(v is None for v in vals) else round(sum(vals), 2)
        out.append({"day": row["day"], "sum": at("current"), "qty": at("current", "orders_qty"),
                    "prev_day": inside[0]["d"]["previous"][i]["day"], "prev": at("previous"),
                    "by_platform": {p: at("current", rows=[s for s in inside if s["platform"] == p])
                                    for p in PLATFORMS if any(s["platform"] == p for s in inside)}})
    return out


# ---------- проблемы ----------

SURE = {"level": "confirmed", "text": "Полный отчёт площадки за весь период"}
ESTIMATE = {"level": "estimate", "text": "По вашим данным, это не факт площадки"}
NO_DATA = {"level": "nodata", "text": "Вывод о продажах делать нельзя"}
STATE = {"level": "confirmed", "text": "Состояние магазина в сервисе"}
NO_ADS = {"level": "nodata", "text": "Расход на рекламу неизвестен"}
WAIT = {"level": "nodata", "text": "Отчёт ещё не загружался"}
ATTRIBUTION = ("Заказ засчитан рекламе по правилам площадки. Поздние заказы ещё могут добавиться, а покупки "
               "после просмотра без клика сюда не входят.")


def _problem(kind, s, urgency, title, reason, action, href, amount=None, amount_label="", confidence=SURE, key="", **extra):
    return {"id": ":".join(str(x) for x in (kind, key) if x != ""), "kind": kind, "shop_id": s["id"], "shop": s["name"],
            "platform": s["platform"], "urgency": urgency, "amount": round(amount, 2) if amount is not None else None,
            "amount_label": amount_label, "title": title, "reason": reason, "confidence": confidence,
            "action": {"label": action, "href": href}, **extra}


def shop_problems(s: dict, days: int, campaigns: list[dict], owner: bool, conn: Optional[dict] = None) -> list[dict]:
    """Проблемы одного магазина. s: {id, name, platform, d, halted, loading, orders_supported, ads_state};
    campaigns: [{advert_id, name, status, spend, views, clicks, atbs, orders, order_sum}] за период."""
    out, d, base, pl = [], s["d"], f"#/shop/{s['id']}", SHORT[s["platform"]]
    span = f"за {days} {plural(days, 'день', 'дня', 'дней')}"
    if conn and conn["level"] == "error":
        out.append(_problem("connection", s, 3, f"{pl} · подключение требует внимания", "; ".join(conn["issues"]) or conn["text"],
                            "Открыть подключение" if owner else "Сообщить руководителю", f"{base}/settings" if owner else "", confidence=STATE))
    if s.get("halted"):
        out.append(_problem("halted", s, 1, f"{pl} · включён стоп-кран", "Сервис ничего не отправляет на площадку по этому магазину.",
                            "Открыть настройки" if owner else "Сообщить руководителю", f"{base}/settings" if owner else "", confidence=STATE))
    if not d:
        out.append(_problem("data_sales", s, 3, f"{pl} · сводка не собрана", "Произошёл сбой при подсчёте. Остальные магазины показаны как обычно.",
                            "Открыть уведомления", "#notices", confidence=NO_DATA))
        return out
    t, gaps = d["totals"], d.get("gaps") or {}
    if not s.get("orders_supported", True) and t["orders_sum"] is None:
        out.append(_problem("unsupported", s, 0, f"{pl} · заказы пока не загружаются",
                            "Ключ принят, но загрузка заказов Ozon в сервисе ещё не подключена. Это ограничение сервиса, а не отсутствие продаж.",
                            "Открыть подключение" if owner else "", f"{base}/settings" if owner else "", confidence=WAIT))
    elif s.get("loading"):
        out.append(_problem("loading", s, 1, f"{pl} · первые данные загружаются", "Доступ проверен. Первая загрузка занимает до часа: площадка ограничивает частоту запросов.",
                            "Открыть магазин", base, confidence=WAIT))
    elif not t["known"]:
        missing = days - (t.get("known_days") or 0)
        out.append(_problem("data_sales", s, 3, f"{pl} · нет отчёта о заказах за {missing} {plural(missing, 'день', 'дня', 'дней')}",
                            _cap(gaps.get("sales") or "Отчёт не получен") + ". Пропуск отчёта — не ноль продаж.",
                            "Открыть уведомления", "#notices", confidence=NO_DATA))
    if s["platform"] == "ozon" and s.get("ads_state") == "off":
        if owner:
            out.append(_problem("ozon_ads", s, 0, "Ozon · реклама не подключена", "Расход и ДРР по Ozon неизвестны. На заказы это не влияет.",
                                "Подключить рекламу", f"{base}/settings/ads", confidence=NO_ADS))
    elif s.get("ads_state") == "ok" and not s.get("loading") and not t["ads_known"]:
        out.append(_problem("data_ads", s, 2, f"{pl} · отчёт о рекламе неполный", _cap(gaps.get("ads") or "Отчёт не получен") + ". Выводы о расходе без заказов не делаем.",
                            "Открыть уведомления", "#notices", confidence=NO_ADS))
    if t["ads_known"]:
        for c in campaigns:
            if c["spend"] >= MIN_SPEND and not c["orders"]:
                out.append(_problem("ads_no_orders", s, 2, f"{pl} · {rub(c['spend'])} {span} без заказов",
                                    f"Кампания «{c['name'] or c['advert_id']}»: {count(c['views'], 'показ', 'показа', 'показов')}, {count(c['clicks'], 'клик', 'клика', 'кликов')}, 0 заказов с рекламы",
                                    "Разобрать кампанию", f"{base}/campaign/{c['advert_id']}", amount=c["spend"], amount_label="расход",
                                    key=c["advert_id"], advert_id=c["advert_id"]))
    products = d.get("products") or []
    low = [p for p in products if p.get("days_left") is not None and p["days_left"] < LOW_DAYS and p["orders_sum"]]
    if low:
        risk = sum(p["orders_sum"] / days * (COVER_DAYS - p["days_left"]) for p in low)
        soon = min(p["days_left"] for p in low)
        out.append(_problem("deficit", s, 3 if soon < 3 else 2,
                            f"{pl} · {len(low)} {plural(len(low), 'товар закончится', 'товара закончатся', 'товаров закончатся')} раньше чем через {LOW_DAYS:.0f} дней",
                            f"Ближайший — через {str(soon).replace(".", ",")} дн. при нынешнем темпе заказов",
                            "Открыть список товаров", "", amount=risk, amount_label=f"заказов под риском на {COVER_DAYS} дней", confidence=ESTIMATE,
                            nm_ids=[p["nm_id"] for p in low]))
    if owner and t["known"] and t["ads_known"]:
        loss = [p for p in products if p.get("profit") is not None and p["profit"] < 0 and p["sales_qty"] and p.get("has_cost") and not p.get("profit_partial")]
        if loss:
            out.append(_problem("loss", s, 2, f"{pl} · {len(loss)} {plural(len(loss), 'товар', 'товара', 'товаров')} с расчётным убытком {span}",
                                "Выкупы × маржа минус реклама — ниже нуля при указанной себестоимости", "Открыть список товаров", "",
                                amount=-sum(p["profit"] for p in loss), amount_label="расчётный убыток", confidence=ESTIMATE,
                                nm_ids=[p["nm_id"] for p in loss]))
    if t["known"] and d["prev_totals"].get("orders_sum") is not None:
        fell = [p for p in products if p.get("orders_delta") is not None and p["orders_delta"] <= DROP_PCT
                and p.get("prev_orders_sum", 0) >= DROP_MIN_SUM]
        if fell:
            out.append(_problem("orders_drop", s, 1, f"{pl} · у {len(fell)} {plural(len(fell), 'товара', 'товаров', 'товаров')} заказы упали на 30% и больше",
                                "Сравнение с прошлым периодом той же длины, оба периода загружены полностью", "Открыть список товаров", "",
                                amount=sum(p["prev_orders_sum"] - p["orders_sum"] for p in fell), amount_label="меньше заказов, чем раньше",
                                nm_ids=[p["nm_id"] for p in fell]))
    return out


def rank(problems: list[dict]) -> list[dict]:
    return sorted(problems, key=lambda p: (-p["urgency"], -(p["amount"] or 0), p["shop_id"], p["id"]))


# ---------- воронка: на каком переходе падает конверсия ----------

MIN_BASE = 100  # меньше событий на входе перехода — разницу не обсуждаем


def funnel(steps: list[tuple[str, str]], cur: dict, prev: Optional[dict]) -> dict:
    """steps: [(поле, название)] по порядку. Возвращает переходы и самый просевший (или причину, почему его нет)."""
    rows = []
    for (a, an), (b, bn) in zip(steps, steps[1:]):
        c = _ratio(cur.get(b), cur.get(a), digits=2)
        p = _ratio(prev.get(b), prev.get(a), digits=2) if prev else None
        enough = (cur.get(a) or 0) >= MIN_BASE and bool(prev) and (prev.get(a) or 0) >= MIN_BASE
        rows.append({"from": an, "to": bn, "from_n": cur.get(a), "to_n": cur.get(b), "rate": c, "prev_rate": p,
                     "change_pct": _pct(c, p) if enough else None, "enough": enough})
    bad = [r for r in rows if r["change_pct"] is not None and r["change_pct"] <= -10]
    worst = min(bad, key=lambda r: r["change_pct"], default=None)
    note = (f"Сильнее всего просел переход «{worst['from'].lower()} → {worst['to'].lower()}»: {worst['prev_rate']:g}% → {worst['rate']:g}%".replace(".", ",")
            if worst else "Прошлый период загружен не полностью — сравнивать переходы не с чем" if prev is None else
            "Заметного падения на переходах нет" if any(r["enough"] for r in rows) else "Событий мало: о падении конверсии судить рано")
    zero = next((r for r in rows if (r["from_n"] or 0) >= MIN_BASE and not r["to_n"]), None)
    if not worst and zero:
        note = f"Обрыв на переходе «{zero['from'].lower()} → {zero['to'].lower()}»: {zero['from_n']} → 0"
    return {"steps": rows, "note": note}


# ---------- гипотезы ----------

STATUS_RU = {"proposed": "Предложено", "check": "На проверке", "confirmed": "Подтверждено", "rejected": "Отклонено",
             "insufficient": "Недостаточно данных"}
HYP = {
    "ctr": {"num": "clicks", "den": "views", "min": 1000, "metric": "CTR рекламы", "title": "Сравнить обложки",
            "change": "Подготовить вторую обложку и сравнить её с текущей на том же товаре",
            "risk": "Новая обложка может оказаться слабее: на время проверки кликов станет меньше",
            "method": "Менять только обложку. Сравнить CTR рекламы за 7 и более полных дней после замены с исходным",
            "stop": "Остановить, если через 7 дней CTR ниже исходного на 20% и больше"},
    "cart": {"num": "cart_count", "den": "open_count", "min": 300, "metric": "Конверсия в корзину", "title": "Проверить цену и описание",
             "change": "Сверить цену с конкурентами и вынести главное отличие товара на первые фото",
             "risk": "Снижение цены уменьшит прибыль с единицы, даже если корзин станет больше",
             "method": "Менять что-то одно: цену или фото. Сравнить конверсию в корзину за 7 и более полных дней с исходной",
             "stop": "Остановить, если прибыль с единицы ушла ниже вашей границы или конверсия не выросла за 14 дней"},
    "order": {"num": "order_count", "den": "cart_count", "min": 100, "metric": "Конверсия из корзины в заказ", "title": "Проверить срок доставки и остаток",
              "change": "Проверить, есть ли товар на складах рядом с покупателями, и при нехватке подготовить поставку",
              "risk": "Лишний запас замораживает деньги и увеличивает хранение",
              "method": "Сравнить конверсию в заказ за 7 и более полных дней после поступления товара с исходной",
              "stop": "Остановить, если за 14 дней конверсия не изменилась"},
}
FALL = 0.8  # метрика ниже 80 % прежней — есть что проверять


def significant(k1: float, n1: float, k2: float, n2: float) -> bool:
    """Две доли различаются сильнее случайного разброса (z ≥ 1,96)."""
    p = (k1 + k2) / (n1 + n2)
    se = math.sqrt(p * (1 - p) * (1 / n1 + 1 / n2)) if 0 < p < 1 else 0
    return se > 0 and abs(k1 / n1 - k2 / n2) / se >= 1.96


def hypotheses(kind: str, rows: list[dict], period: dict) -> list[dict]:
    """rows: [{nm_id, article, cur: {num, den}, prev: {num, den}}] — только товары с полными данными обоих периодов.
    Подтверждённое падение -> «Предложено»; падение на малом числе событий -> «Недостаточно данных»."""
    h, out = HYP[kind], []
    for r in rows:
        n1, n2 = r["cur"].get(h["den"]) or 0, r["prev"].get(h["den"]) or 0
        k1, k2 = r["cur"].get(h["num"]) or 0, r["prev"].get(h["num"]) or 0
        if not n1 or not n2 or not k2 or k1 / n1 > FALL * k2 / n2:
            continue
        enough = min(n1, n2) >= h["min"] and significant(k1, n1, k2, n2)
        if not enough and min(n1, n2) < h["min"] / 4:
            continue  # событий так мало, что говорить не о чем
        base, was = round(k1 / n1 * 100, 2), round(k2 / n2 * 100, 2)
        out.append({"key": f"{kind}:{r['nm_id']}", "kind": kind, "nm_id": r["nm_id"], "article": r.get("article"), "title": h["title"],
                    "status": "proposed" if enough else "insufficient",
                    "observation": f"{h['metric']}: было {was:g}%, стало {base:g}%".replace(".", ","),
                    "metric": h["metric"], "base": base, "was": was, "events": n1, "events_prev": n2, "min_events": h["min"], "period": period,
                    "change": h["change"], "risk": h["risk"], "method": h["method"], "stop": h["stop"]})
    return sorted(out, key=lambda x: (x["status"] != "proposed", -x["events"]))


def measure(kind: str, base: float, num: float, den: float, days: int) -> dict:
    """Результат проверки: значение после решения и хватает ли данных, чтобы его подтвердить."""
    h = HYP[kind]
    enough = den >= h["min"] and days >= 7
    return {"value": round(num / den * 100, 2) if den else None, "events": den, "days": days, "base": base, "enough": enough,
            "note": None if enough else f"Нужно не меньше 7 полных дней и {h['min']} событий, пока {days} дн. и {den:.0f}"}
