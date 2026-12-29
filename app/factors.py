"""Что влияет на продажи: проверка факторов ранжирования WB на данных своего магазина. Чистая логика, считает код.

WB не раскрывает формулу выдачи. Продавцы и сам WB называют факторы (RANKING_PRIOR), но вес у каждого свой в
каждой категории, поэтому мы проверяем их на своих цифрах двумя способами:

1. Внутри товара, по дням (within): у одного и того же товара сравниваются дни, когда фактор был, и дни, когда
   его не было, — например, дни с остатком на складах WB и дни только со своим складом. Заказы каждого товара
   делятся на его средние заказы, поэтому товары с разными продажами складываются честно. lift = во сколько раз
   заказов больше в дни «А», чем в дни «Б». Это ближе всего к причине: товар тот же, меняется один фактор
   (но не только он — сезон, акции, конкуренты; поэтому есть уверенность и число дней).
2. Между товарами (across): ранговая корреляция Спирмена признака (отзывы, рейтинг, локализация, позиция) с
   заказами в день и сравнение лидеров продаж с остальными. Это связь, а не причина: товар может продаваться
   потому, что у него много отзывов, а может набрать отзывы, потому что продаётся.

Плюс по каждому товару — флаги: скрыт из каталога, рейтинг ниже конкурентов категории, нет на складах WB,
низкая локализация, плохая конверсия карточки. Выводы из этого делает ИИ раз в неделю (factors_runner.learn)
и записывает в долгую память как «выводы из опыта»; новые данные их подтверждают или заменяют.
"""
import statistics
from typing import Callable, Optional

MIN_SIDE_DAYS = 3        # меньше дней на одной стороне — товар в сравнение не берём
MIN_PRODUCTS_ACROSS = 6  # корреляция между товарами — от 6 товаров
PRICE_BAND = 0.02        # цена в пределах ±2 % от медианы товара — «обычная», не сравниваем
EFFECT_MIN = 0.10        # разница меньше 10 % — фактор заметно не влияет

# Что известно о выдаче WB (официально и по опыту продавцов, 2025–2026). ИИ проверяет это на данных магазина.
RANKING_PRIOR = [
    "Скорость доставки: WB поднимает в выдаче товары, которые быстрее доставить покупателю (склад ближе к "
    "региону, время сборки FBS). Важна быстрая доставка, а не модель FBS/FBO сама по себе; товар на многих "
    "складах WB ближе к большему числу покупателей. Показатель — локализация заказов.",
    "Поведение покупателей: CTR (переходы из выдачи), конверсия в корзину и заказ, выкуп — выкуп весит больше "
    "заказов. Оборот за последний месяц: товар, который продаётся, поднимается выше.",
    "Цена для покупателя (с учётом СПП и скидок) относительно похожих товаров.",
    "Рейтинг и отзывы: влияют на конверсию карточки, прямое влияние на позицию доказано слабо; низкий рейтинг "
    "и скрытие карточки из каталога выдачу обрушивают.",
    "Реклама: в 2026 году верх выдачи почти полностью рекламный; органические позиции зависят от продаж, "
    "которые приводит и реклама.",
    "Карточка: название, характеристики и описание по поисковым запросам, фото и видео — влияют на попадание "
    "в выдачу по запросам (индексацию) и на CTR. Отчёт WB «Поисковые запросы: ваши товары» даёт рекомендации "
    "по факторам ранжирования (с сентября 2026).",
]


def _num(v) -> Optional[float]:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _median(vals) -> Optional[float]:
    vals = [v for v in vals if v is not None]
    return statistics.median(vals) if vals else None


def _mean(vals) -> Optional[float]:
    vals = [v for v in vals if v is not None]
    return sum(vals) / len(vals) if vals else None


# ---- ряды «товар × день» ----

SNAP_FIELDS = ("wb_stock", "mp_stock", "localization", "rating", "feedback_rating", "feedbacks", "rating_percentile",
               "shadowed", "position", "visibility", "search_opens", "search_carts", "search_orders", "advertised")


def series(days: list[str], sales: list[dict], funnel: list[dict], ads: list[dict], snaps: list[dict],
           ads_known: Optional[set] = None, sales_known: Optional[set] = None) -> dict[int, list[dict]]:
    """Ряд по каждому товару за дни days. Цена — средняя цена заказа продавца за день (без СПП); в дни без заказов
    берётся последняя известная. Снимки карточки (ProductDay) — как есть, без заполнения пропусков."""
    want = set(days)
    nms = {r["nm_id"] for r in sales if r["day"] in want} | {s["nm_id"] for s in snaps if s["day"] in want}
    by = {nm: {d: {"day": d, "orders": 0, "orders_sum": 0.0, "opens": None, "carts": None, "spend": 0.0,
                   "ad_orders": 0, **{k: None for k in SNAP_FIELDS}} for d in days} for nm in nms}
    for r in sales:
        x = by.get(r["nm_id"], {}).get(r["day"])
        if x is not None:
            x["orders"] += r.get("orders_qty") or 0
            x["orders_sum"] += r.get("orders_sum") or 0.0
    for f in funnel:
        x = by.get(f["nm_id"], {}).get(f["day"])
        if x is not None:
            x["opens"] = (x["opens"] or 0) + (f.get("open_count") or 0)
            x["carts"] = (x["carts"] or 0) + (f.get("cart_count") or 0)
    for a in ads:
        x = by.get(a["nm_id"], {}).get(a["day"])
        if x is not None:
            x["spend"] += a.get("spend") or 0.0
            x["ad_orders"] += a.get("orders") or 0
    for s in snaps:
        x = by.get(s["nm_id"], {}).get(s["day"])
        if x is not None:
            x.update({k: s.get(k) for k in SNAP_FIELDS if s.get(k) is not None})
    ads_from = min((a["day"] for a in ads), default=None)  # раньше истории расходов «без рекламы» неизвестно
    out = {}
    for nm, rows in by.items():
        ordered, price = [rows[d] for d in sorted(rows)], None
        # ряд товара — с первого дня, когда о нём что-то известно: до этого он мог ещё не продаваться
        first = next((i for i, r in enumerate(ordered) if r["orders"] or r["wb_stock"] is not None), None)
        ordered = ordered[first:] if first is not None else []
        if sales_known is not None:  # незагруженный день — не день без заказов
            ordered = [r for r in ordered if r["day"] in sales_known]
        for r in ordered:
            r["ads_known"] = r["day"] in ads_known if ads_known is not None else ads_from is not None and r["day"] >= ads_from
            if r["orders"]:
                price = r["orders_sum"] / r["orders"]
            r["price"] = price
            r["in_stock"] = None if r["wb_stock"] is None else (r["wb_stock"] or 0) + (r["mp_stock"] or 0) > 0
        out[nm] = ordered
    return out


# ---- фактор внутри товара: дни «А» против дней «Б» ----

def _split_value(rows, key, better_low: bool, band: float = 0.0, min_spread: float = 0.0):
    """Делит дни товара по обычному значению признака: True — «лучше обычного», False — «хуже», None — около него.
    Обычное — медиана; если признак принимает всего пару значений и медиана совпала с одним из них, — середина
    между минимумом и максимумом."""
    vals = [r[key] for r in rows if r.get(key) is not None]
    if len(vals) < 2 * MIN_SIDE_DAYS or max(vals) - min(vals) < max(min_spread, 1e-9):
        return [None] * len(rows)

    def sides(thr):
        out = []
        for r in rows:
            v = r.get(key)
            if v is None or v == thr or (band and abs(v - thr) <= abs(thr) * band):
                out.append(None)
            else:
                out.append((v < thr) if better_low else (v > thr))
        return out
    out = sides(statistics.median(vals))
    if out.count(True) < MIN_SIDE_DAYS or out.count(False) < MIN_SIDE_DAYS:
        out = sides((min(vals) + max(vals)) / 2)
    return out


def _sides_wb_stock(rows):
    # сравниваем только дни, когда товар вообще был в наличии: иначе «нет заказов» — из-за пустого склада
    return [None if not r["in_stock"] or r["wb_stock"] is None else r["wb_stock"] > 0 for r in rows]


def _sides_ads(rows):
    return [r["spend"] > 0 if r["ads_known"] and r["in_stock"] is not False else None for r in rows]


FACTORS: list[tuple[str, str, str, str, str, Callable]] = [
    # key, название, дни «А», дни «Б», метрика, разбиение
    ("wb_stock", "Остаток на складах WB", "есть на складах WB", "только свой склад", "orders", _sides_wb_stock),
    ("localization", "Локализация (доставка из склада в регионе покупателя)", "локализация выше обычной",
     "ниже обычной", "orders", lambda rows: _split_value(rows, "localization", better_low=False, min_spread=5)),
    ("price", "Цена", "цена ниже обычной", "цена выше обычной", "orders",
     lambda rows: _split_value(rows, "price", better_low=True, band=PRICE_BAND)),
    ("ads", "Реклама", "с рекламой", "без рекламы", "orders", _sides_ads),
    ("position", "Позиция в поиске", "позиция выше обычной", "ниже обычной", "orders",
     lambda rows: _split_value(rows, "position", better_low=True, min_spread=3)),
    ("visibility", "Видимость в поиске", "видимость выше обычной", "ниже обычной", "orders",
     lambda rows: _split_value(rows, "visibility", better_low=False, min_spread=3)),
    ("rating", "Рейтинг по отзывам", "рейтинг выше обычного", "ниже обычного", "orders",
     lambda rows: _split_value(rows, "feedback_rating", better_low=False, min_spread=0.05)),
]


def confidence(products: int, days_a: int, days_b: int) -> str:
    low_side = min(days_a, days_b)
    if products >= 5 and low_side >= 40:
        return "высокая"
    if products >= 2 and low_side >= 14:
        return "средняя"
    return "низкая"


def within(data: dict[int, list[dict]], split: Callable, metric: str = "orders") -> Optional[dict]:
    """Сравнение дней «А» и «Б» внутри каждого товара. Значения метрики нормированы на среднее товара."""
    a_vals, b_vals, products, per_nm = [], [], 0, {}
    for nm, rows in data.items():
        sides = split(rows)
        a = [r[metric] for r, s in zip(rows, sides) if s is True and r.get(metric) is not None]
        b = [r[metric] for r, s in zip(rows, sides) if s is False and r.get(metric) is not None]
        if len(a) < MIN_SIDE_DAYS or len(b) < MIN_SIDE_DAYS:
            continue
        avg = (sum(a) + sum(b)) / (len(a) + len(b))
        if avg <= 0:
            continue
        a_vals += [v / avg for v in a]
        b_vals += [v / avg for v in b]
        products += 1
        ma, mb = sum(a) / len(a), sum(b) / len(b)
        per_nm[nm] = {"a": round(ma, 2), "b": round(mb, 2), "days_a": len(a), "days_b": len(b),
                      "lift": round(ma / mb, 2) if mb > 0 else None}
    if not products:
        return None
    ma, mb = sum(a_vals) / len(a_vals), sum(b_vals) / len(b_vals)
    lift = ma / mb if mb > 0 else None
    return {"lift": round(lift, 2) if lift is not None else None,
            "change_pct": round((lift - 1) * 100) if lift is not None else None,
            "products": products, "days_a": len(a_vals), "days_b": len(b_vals),
            "confidence": confidence(products, len(a_vals), len(b_vals)), "by_product": per_nm}


def verdict(f: dict) -> str:
    if f.get("lift") is None:
        return "нет данных"
    if abs(f["lift"] - 1) < EFFECT_MIN:
        return "заметно не влияет"
    return "помогает" if f["lift"] > 1 else "мешает"


def within_all(data: dict[int, list[dict]]) -> list[dict]:
    out = []
    for key, title, a, b, metric, split in FACTORS:
        r = within(data, split, metric)
        row = {"key": key, "title": title, "a": a, "b": b, "metric": "заказы в день"}
        if r is None:
            row.update(lift=None, change_pct=None, products=0, days_a=0, days_b=0, confidence="нет данных",
                       verdict="нет данных", by_product={})
        else:
            row.update(r, verdict=verdict(r))
        out.append(row)
    return out


# ---- между товарами ----

def per_product(data: dict[int, list[dict]]) -> dict[int, dict]:
    """Итоги товара за окно: заказы в день, конверсия, средние признаки."""
    out = {}
    for nm, rows in data.items():
        if not rows:
            continue
        n = len(rows)
        opens = sum(r["opens"] or 0 for r in rows if r["opens"] is not None)
        known_open = any(r["opens"] is not None for r in rows)
        orders = sum(r["orders"] for r in rows)
        funnel_orders = sum(r["orders"] for r in rows if r["opens"] is not None)
        stock_known = [r for r in rows if r["wb_stock"] is not None]
        last = lambda k: next((r[k] for r in reversed(rows) if r.get(k) is not None), None)
        out[nm] = {
            "orders_day": round(orders / n, 2), "orders": orders,
            "conv": round(funnel_orders / opens * 100, 2) if known_open and opens >= 30 else None,
            "opens_day": round(opens / sum(1 for r in rows if r["opens"] is not None), 1) if known_open else None,
            "price": round(_median([r["price"] for r in rows]), 0) if _median([r["price"] for r in rows]) else None,
            "feedbacks": last("feedbacks"), "feedback_rating": last("feedback_rating"), "rating": last("rating"),
            "rating_percentile": last("rating_percentile"), "shadowed": last("shadowed"),
            "localization": _round(_mean([r["localization"] for r in rows]), 1),
            "wb_days_pct": round(sum(1 for r in stock_known if r["wb_stock"]) / len(stock_known) * 100)
            if stock_known else None,
            "oos_days": sum(1 for r in stock_known if r["in_stock"] is False),
            "position": _round(_mean([r["position"] for r in rows]), 0),
            "visibility": _round(_mean([r["visibility"] for r in rows]), 1),
            "ad_share": round(sum(r["ad_orders"] for r in rows) / orders * 100) if orders else None,
            "spend": round(sum(r["spend"] for r in rows), 0),
        }
    return out


def _round(v, d):
    return round(v, d) if v is not None else None


def _ranks(vals: list[float]) -> list[float]:
    order = sorted(range(len(vals)), key=lambda i: vals[i])
    ranks = [0.0] * len(vals)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and vals[order[j + 1]] == vals[order[i]]:
            j += 1
        for k in range(i, j + 1):
            ranks[order[k]] = (i + j) / 2 + 1
        i = j + 1
    return ranks


def spearman(xs: list[float], ys: list[float]) -> Optional[float]:
    if len(xs) < 3:
        return None
    rx, ry = _ranks(xs), _ranks(ys)
    mx, my = sum(rx) / len(rx), sum(ry) / len(ry)
    cov = sum((a - mx) * (b - my) for a, b in zip(rx, ry))
    vx, vy = sum((a - mx) ** 2 for a in rx), sum((b - my) ** 2 for b in ry)
    return round(cov / (vx * vy) ** 0.5, 2) if vx and vy else None


ACROSS = [  # признак, название, лучше — больше (True) или меньше (False)
    ("feedbacks", "Число оценок за год", True),
    ("feedback_rating", "Рейтинг по отзывам", True),
    ("rating_percentile", "Рейтинг лучше, чем у % товаров категории", True),
    ("localization", "Локализация, %", True),
    ("wb_days_pct", "Дни с остатком на складах WB, %", True),
    ("position", "Средняя позиция в поиске", False),
    ("visibility", "Видимость в поиске, %", True),
    ("price", "Цена", False),
    ("conv", "Конверсия переход → заказ, %", True),
]


def across(prod: dict[int, dict]) -> list[dict]:
    """Связь признака с продажами между товарами (Спирмен) и медианы у лидеров и остальных."""
    selling = {nm: p for nm, p in prod.items() if p["orders"] > 0}
    ranked = sorted(selling, key=lambda nm: -selling[nm]["orders_day"])
    top_n = max(1, len(ranked) // 4)
    leaders, rest = set(ranked[:top_n]), set(ranked[top_n:])
    out = []
    for key, title, more_better in ACROSS:
        pairs = [(p[key], p["orders_day"]) for p in selling.values() if p.get(key) is not None]
        rho = spearman([float(a) for a, _ in pairs], [b for _, b in pairs]) if len(pairs) >= MIN_PRODUCTS_ACROSS else None
        lead = _median([selling[nm].get(key) for nm in leaders])
        other = _median([selling[nm].get(key) for nm in rest])
        strength = None if rho is None else ("сильная" if abs(rho) >= 0.5 else "умеренная" if abs(rho) >= 0.3 else "слабая")
        out.append({"key": key, "title": title, "rho": rho, "products": len(pairs), "strength": strength,
                    "direction": None if rho is None or abs(rho) < 0.3 else
                    ("лучше — больше продаж" if (rho > 0) == more_better else "лучше — меньше продаж"),
                    "leaders": _round(lead, 2), "others": _round(other, 2)})
    return out


# ---- флаги по товару ----

def _ru(v, d: int = 1) -> str:
    """Число по-русски: 4,5 вместо 4.5, без лишних нулей."""
    return f"{round(float(v), d):g}".replace(".", ",")


def flags(p: dict, shop: dict) -> list[dict]:
    """Что мешает товару продаваться. level: 3 — срочно, 2 — важно, 1 — заметить."""
    out = []

    def add(level, text):
        out.append({"level": level, "text": text})
    if p.get("shadowed"):
        add(3, "скрыт из каталога WB — в поиске и каталоге не показывается")
    if p.get("oos_days"):
        add(3 if p["oos_days"] >= 3 else 2, f"не было в наличии {p['oos_days']} дн. — WB опускает такие товары в выдаче")
    if p.get("rating_percentile") is not None and p["rating_percentile"] < 30:
        add(2, f"рейтинг лучше, чем только у {_ru(p['rating_percentile'], 0)} % товаров категории")
    elif p.get("feedback_rating") is not None and p["feedback_rating"] < 4.5:
        add(2, f"рейтинг по отзывам {_ru(p['feedback_rating'], 2)} — ниже 4,5")
    if p.get("feedbacks") is not None and p["feedbacks"] < 10 and p["orders"] > 0:
        add(1, f"мало оценок ({p['feedbacks']}) — покупатели меньше доверяют карточке")
    if p.get("wb_days_pct") == 0 and p.get("orders_day", 0) >= 0.3:
        add(2, "только на своём складе: доставка дольше, чем со складов WB у покупателя")
    if p.get("localization") is not None and p["localization"] < 50:
        add(2, f"локализация {_ru(p['localization'], 0)} % — больше половины заказов везут из другого региона")
    if p.get("position") is not None and p["position"] > 100:
        add(1, f"средняя позиция в поиске {_ru(p['position'], 0)} — дальше первых 100")
    med = shop.get("conv_median")
    if p.get("conv") is not None and med and p["conv"] < med * 0.5:
        add(2, f"конверсия переход → заказ {_ru(p['conv'], 2)} % — вдвое ниже обычной для магазина ({_ru(med, 2)} %): "
               "фото, цена, отзывы или описание")
    return sorted(out, key=lambda f: -f["level"])


# ---- отчёт ----

def report(days: list[str], sales: list[dict], funnel: list[dict], ads: list[dict], snaps: list[dict],
           info: Optional[dict[int, dict]] = None, ads_known: Optional[set] = None,
           sales_known: Optional[set] = None) -> dict:
    """info: {nm_id: {article, subject, title}}."""
    info = info or {}
    data = series(days, sales, funnel, ads, snaps, ads_known, sales_known)
    prod = per_product(data)
    convs = [p["conv"] for p in prod.values() if p["conv"] is not None]
    shop = {"conv_median": round(statistics.median(convs), 2) if convs else None}
    products = []
    for nm, p in sorted(prod.items(), key=lambda kv: -kv[1]["orders_day"]):
        fl = flags(p, shop)
        products.append({"nm_id": nm, **{k: (info.get(nm) or {}).get(k) for k in ("article", "subject", "title")},
                         **p, "flags": fl})
    snap_days = sorted({s["day"] for s in snaps if s["day"] in set(days)})
    return {"days": len(days), "from": days[0] if days else None, "to": days[-1] if days else None,
            "snapshot_days": len(snap_days), "has_search": any(s.get("position") is not None for s in snaps),
            "has_rating": any(s.get("feedback_rating") is not None for s in snaps),
            "within": within_all(data), "across": across(prod), "shop": shop, "products": products,
            "prior": RANKING_PRIOR}


def compact(rep: dict, top: int = 25) -> dict:
    """Для ИИ: без разбивки по товарам внутри факторов, только товары с флагами и лидеры."""
    within_c = [{k: v for k, v in f.items() if k != "by_product"} for f in rep["within"]]
    prods = [p for p in rep["products"] if p["flags"]][:top]
    leaders = rep["products"][:10]
    keep = ("nm_id", "article", "subject", "orders_day", "conv", "price", "feedbacks", "feedback_rating",
            "rating_percentile", "localization", "wb_days_pct", "position", "visibility", "ad_share")
    return {"period": f"{rep['from']} — {rep['to']}", "snapshot_days": rep["snapshot_days"],
            "has_search": rep["has_search"], "has_rating": rep["has_rating"], "within": within_c,
            "across": rep["across"], "shop": rep["shop"],
            "leaders": [{k: p.get(k) for k in keep} for p in leaders],
            "problems": [{k: p.get(k) for k in ("nm_id", "article", "orders_day")} | {"flags": [f["text"] for f in p["flags"]]}
                         for p in prods]}
