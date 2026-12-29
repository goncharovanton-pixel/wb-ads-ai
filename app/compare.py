"""«Сравнить товары»: расчёт до закупки. Чистые функции, без базы и сети.

Единица счёта — отправка (заказ). Покупатель либо выкупает её, либо отказывается (невыкуп):
  на отправку:  доставка вперёд, реклама, сборка и отгрузка FBS;
  на выкуп:     комиссия, налог с оборота, себестоимость, упаковка, прочие, приёмка FBW;
  на невыкуп:   доставка обратно (товар возвращается на склад, а не списывается — это не возврат продавцу);
  на период:    хранение FBW (за дни оборачиваемости).
Прибыль на выкуп = цена − расходы на выкуп − (все расходы на отправки и невыкупы) / выкупы. Двойного счёта нет:
реклама считается один раз (₽ на отправку либо % цены), логистика — только по тарифу или вручную.
Прогноз — это допущение продавца, а не факт: в ответе он так и называется.
"""
import math
from decimal import Decimal
from typing import Any, Optional

DAYS_MONTH = 30
SCHEMES = ("fbw", "fbs")                      # fbw = склад WB (он же FBO), fbs = свой склад
COUNTRIES = {"RU": "Россия", "BY": "Беларусь"}
CURRENCIES = ("RUB", "BYN")
STALE_DAYS = 7                                 # тариф старше — не подставляем сами
# база налога — допущение продавца, а не вывод сервиса: какая применяется, зависит от режима и договора
TAX_BASES = {"revenue": "цена продавца", "buyer": "цена покупателя (после СПП)", "manual": "сумма, заданная вручную",
             "profit": "прибыль"}
TAX_NOTE = "База налога — ваше допущение, не налоговая консультация: уточните у бухгалтера, какая применяется к вам."
TAX_MISSING = {"spp": "СПП (нужна для базы от цены покупателя)", "tax_base": "выбранная база налога",
               "tax_base_amount": "база налога на 1 выкуп"}

# без этих данных не считаем и не рекомендуем: ничего не подставляем «по умолчанию»
CRITICAL = {"price": "цена продавца", "cost": "себестоимость", "commission": "комиссия площадки",
            "buyout": "процент выкупа", "orders_per_day": "прогноз заказов в день", "tax_rate": "налоговая нагрузка",
            "delivery_fwd": "доставка до покупателя"}
OPTIONAL_ZERO = ("pack", "other", "ads", "reverse", "acceptance", "storage_per_day", "fbs_handling")  # ноль — только заданный явно


def num(v: Any) -> Optional[float]:
    if v is None or v == "" or isinstance(v, bool):
        return None
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) else None


def volume_l(l, w, h) -> Optional[float]:
    """Литры из габаритов упаковки в см."""
    a = [num(x) for x in (l, w, h)]
    return None if any(x is None or x <= 0 for x in a) else a[0] * a[1] * a[2] / 1000


def delivery_by_volume(base: Optional[float], liter: Optional[float], vol: Optional[float]) -> Optional[float]:
    """Тариф WB: первый литр + каждый следующий (коэффициент склада уже учтён в тарифе)."""
    if base is None or vol is None:
        return None
    return base + max(vol - 1, 0) * (liter or 0)


def money_scale(item_cur: str, calc_cur: str, fx: Optional[dict]) -> tuple[Optional[float], Optional[str]]:
    """Множитель из валюты тарифа/ввода в валюту расчёта. Разные валюты — только с курсом, датой и источником."""
    if item_cur == calc_cur:
        return 1.0, None
    r = num((fx or {}).get("rate"))
    if not r or r <= 0 or not (fx or {}).get("date") or not (fx or {}).get("source"):
        return None, f"{item_cur} и {calc_cur} не смешиваем без курса: укажите курс, дату и источник"
    return r, None


def _dec(v) -> Decimal:
    """Число из ввода как есть: 100.15 — ровно 100,15, а не ближайшая двоичная дробь."""
    return Decimal(str(num(v) or 0))


def unit_money(s: dict) -> Decimal:
    """Сколько денег нужно на одну штуку: закупка и упаковка, без погрешности."""
    return _dec(s.get("cost")) + _dec(s.get("pack"))


def affordable(budget: float, unit: Decimal, need: int) -> int:
    """Сколько целых штук хватает по бюджету. Единый расчёт для сравнения и поиска предельной закупки."""
    return int(_dec(budget) // unit) if unit > 0 else need


def ceil_units(x: float) -> int:
    """Вверх до целого без двоичного хвоста: 100 × 7 % = 7,000000000000001 — это 7 шт., а не 8."""
    return math.ceil(round(x, 9))


def _dec9(v) -> Decimal:
    """Расчётное число (прибыль, доля выкупа) без двоичного хвоста: 9 знаков отсекают шум float, не граничные копейки."""
    return Decimal(str(round(float(v), 9)))


def ceil_dec(x: Decimal) -> int:
    """Вверх до целого по точной десятичной арифметике: без компенсации хвоста, граница цели не размывается."""
    return int(x.to_integral_value(rounding="ROUND_CEILING"))


def _settings(common: dict, item: dict) -> dict:
    """Общие настройки + переопределения по товару (пустое значение не переопределяет)."""
    s = {k: v for k, v in (common or {}).items() if v not in (None, "")}
    s.update({k: v for k, v in item.items() if v not in (None, "")})
    return s


def _ads_per_order(s: dict, price: float) -> tuple[Optional[float], str]:
    a, p = num(s.get("ads")), num(s.get("ads_pct"))
    if a is not None:
        return a, "₽ на отправку"
    if p is not None:
        return price * p / 100, f"{p:g} % цены на отправку"
    return None, ""


def tax_ratio(s: dict) -> tuple[Optional[float], Optional[str]]:
    """База налога с оборота как доля цены продавца, или (None, чего не хватает).
    Доля считается от введённой цены: при стрессе и поиске безубыточной цены база меняется вместе с ценой.
    Цена покупателя берётся один раз — СПП из неё повторно не вычитается."""
    base = s.get("tax_base") or "revenue"
    if base not in TAX_BASES:
        return None, "tax_base"
    price = num(s.get("price"))
    if base in ("revenue", "profit") or num(s.get("tax_rate")) == 0:
        return 1.0, None
    if base == "manual":
        amount = num(s.get("tax_base_amount"))
        return (amount / price, None) if amount is not None and amount >= 0 else (None, "tax_base_amount")
    spp = num(s.get("spp"))
    if spp is None or not 0 <= spp < 100:
        return None, "spp"
    shown = num(s.get("buyer_price")) if s.get("price_mode") == "buyer" else round(price * (1 - spp / 100), 2)
    return shown / price, None


def economics(s: dict, price_k: float = 1.0, buyout_d: float = 0.0, cost_k: float = 1.0) -> dict:
    """Экономика одного товара. price_k/buyout_d/cost_k — стресс: цена ×k, выкуп +d п.п., расходы ×k.
    Возвращает per_* — на выкуп, с формулами. Нет критичных данных — blocked."""
    miss = [k for k in CRITICAL if num(s.get(k)) is None and not (k == "tax_rate" and num(s.get("tax_rate")) == 0)]
    if miss:
        return {"blocked": True, "missing": miss}
    price = num(s["price"]) * price_k
    b = min(1.0, max(0.0, (num(s["buyout"]) + buyout_d) / 100))
    if price <= 0:
        return {"blocked": True, "missing": ["price"]}
    z = lambda k: (num(s.get(k)) or 0.0) * cost_k
    ratio = s.get("_tax_ratio")       # зафиксирована в evaluate по введённой цене
    if ratio is None:
        ratio, lack = tax_ratio(s)
        if lack:
            return {"blocked": True, "missing": [lack]}
    comm_pct = num(s["commission"])
    tax_rate = num(s["tax_rate"])
    base = s.get("tax_base") or "revenue"
    fwd, ads = z("delivery_fwd"), 0.0
    a, _ = _ads_per_order(s, price)
    if a is not None:
        ads = a * cost_k
    handling = z("fbs_handling") if s.get("scheme") == "fbs" else 0.0
    acceptance = z("acceptance") if s.get("scheme") == "fbw" else 0.0
    rev = z("reverse")
    turnover = num(s.get("turnover_days")) or 0.0
    storage_period = z("storage_per_day") * turnover if s.get("scheme") == "fbw" else 0.0   # за один оборот на единицу
    per_ship = fwd + ads + handling                      # на каждую отправку
    commission = price * comm_pct / 100
    tax_base = None if base == "profit" else price * ratio
    tax_turn = 0.0 if tax_base is None else tax_base * tax_rate / 100
    unit_pre = price - commission - tax_turn - z("cost") - z("pack") - z("other") - acceptance - storage_period
    if b <= 0:   # никто не выкупает: выручки нет, расходы на отправки остаются; на выкуп считать нечего
        return {"blocked": False, "buyout": 0.0, "per_shipment": per_ship, "per_buyout_before_ship": unit_pre,
                "profit_per_buyout": None, "zero_buyout": True, "price": price, "commission": commission,
                "tax_turnover": tax_turn, "tax_base": tax_base,
                "loss_per_shipment": per_ship + rev, "orders_per_buyout": None}
    ships_per_buyout = 1 / b
    ship_cost = ships_per_buyout * per_ship + (ships_per_buyout - 1) * rev
    pre_tax = unit_pre - ship_cost
    tax_profit = max(pre_tax, 0) * tax_rate / 100 if base == "profit" else 0.0
    profit = pre_tax - tax_profit
    return {"blocked": False, "buyout": b, "price": price, "commission": commission, "tax_turnover": tax_turn,
            "tax_base": tax_base, "tax_base_kind": base, "tax_rate": tax_rate, "tax_profit": tax_profit, "cost": z("cost"), "pack": z("pack"), "other": z("other"), "acceptance": acceptance,
            "storage": storage_period, "forward": fwd, "ads": ads, "handling": handling, "reverse": rev,
            "per_shipment": per_ship, "orders_per_buyout": ships_per_buyout, "shipping_per_buyout": ship_cost,
            "profit_per_buyout": profit, "profit_before_tax": pre_tax, "margin": profit / price,
            "invest_per_unit": z("cost") + z("pack")}


def shipping_total(shipments: float, buyout_pct: float, fwd: float, rev: float) -> dict:
    """Расходы на доставку за период: вперёд за каждую отправку, обратно за каждый невыкуп.
    100 отправок, 80 выкупов, 40 и 20 → 4000 + 20×20 = 4400, 55 на выкуп."""
    bought = shipments * buyout_pct / 100
    refused = shipments - bought
    total = shipments * fwd + refused * rev
    return {"shipments": shipments, "buyouts": bought, "refusals": refused, "total": total,
            "per_buyout": total / bought if bought else None}


def apply_spp(s: dict) -> tuple[dict, dict]:
    """СПП (скидка WB за счёт площадки). «Не задана» и 0 % — разные вещи.
    Режим seller (по умолчанию): цена продавца P после его скидок задана, цена покупателя ≈ P × (1 − s/100).
    Режим buyer: задана цена покупателя B → цена продавца P = B / (1 − s/100). Без СПП в этом режиме не считаем.
    Выручка продавца — это P; СПП из неё второй раз не вычитается. Кошелёк WB и личные условия сюда не входят."""
    info: dict = {"mode": s.get("price_mode") or "seller", "spp_known": False, "spp": None, "buyer_price": None,
                  "note": "Цена покупателя ориентировочная: не включает WB Кошелёк и персональные условия, с чеком может не совпасть."}
    raw = s.get("spp")
    spp = num(raw) if raw not in (None, "") else None
    if raw not in (None, "") and spp is None:
        return s, {**info, "error": "СПП должна быть числом"}
    if spp is not None and not (0 <= spp < 100):
        return s, {**info, "error": "СПП должна быть от 0 до 99,99 %"}
    info["spp_known"], info["spp"] = spp is not None, spp
    if info["mode"] == "buyer":
        bp = num(s.get("buyer_price"))
        if bp is None or bp <= 0:
            return s, {**info, "error": "Укажите цену покупателя больше нуля", "missing": "buyer_price"}
        if spp is None:
            return s, {**info, "error": "Для расчёта от цены покупателя нужна СПП (0 % — только если известно, что скидки нет)", "missing": "spp"}
        seller = round(bp / (1 - spp / 100), 2)
        info["buyer_price"] = bp
        return {**s, "price": seller}, info
    price = num(s.get("price"))
    if spp is not None and price is not None and price > 0:
        info["buyer_price"] = round(price * (1 - spp / 100), 2)
    elif spp is None:
        info["note"] = "СПП неизвестна: расчёт от цены продавца, цену на витрине не обещаем."
    return s, info


def evaluate(common: dict, item: dict, budget: float, horizon_days: int, target: float, stress: dict) -> dict:
    """Один товар: расчёт, спрос, ограничение бюджетом, стресс, предел рекламы, безубыточная цена, обратная задача."""
    s = _settings(common, item)
    name = item.get("name") or "Без названия"
    s, spp_info = apply_spp(s)
    if spp_info.get("error"):
        return {"name": name, "id": item.get("id"), "scheme": s.get("scheme"), "status": "no_data", "warnings": [],
                "missing": [spp_info["error"]], "missing_keys": [spp_info.get("missing", "spp")], "spp": spp_info,
                "note": "Некорректные данные по цене или СПП — не считаем."}
    s["_tax_ratio"] = None            # из ввода эту служебную долю не берём
    if num(s.get("price")):
        s["_tax_ratio"] = tax_ratio(s)[0]
    base = economics(s)
    if s.get("fx_error"):
        return {"name": name, "id": item.get("id"), "scheme": s.get("scheme"), "status": "no_data", "warnings": [],
                "missing": ["курс валюты (" + s["fx_error"] + ")"], "missing_keys": ["fx"],
                "note": "Тариф и расчёт в разных валютах без курса — не считаем."}
    out: dict = {"name": name, "id": item.get("id"), "scheme": s.get("scheme"), "status": "ok", "warnings": [],
                 "seller_price": num(s.get("price")), "spp": spp_info, "buyer_price": spp_info["buyer_price"]}
    if base["blocked"]:
        out.update(status="no_data", missing=[CRITICAL.get(k) or TAX_MISSING[k] for k in base["missing"]], missing_keys=base["missing"],
                   note="Не хватает критичных данных — рекомендацию не даём, ноль и чужие ставки не подставляем.")
        return out
    out["tax"] = tax_view(s, base, spp_info)
    q = num(s["orders_per_day"])
    if q is None or q < 0:
        out.update(status="no_data", missing=[CRITICAL["orders_per_day"]], missing_keys=["orders_per_day"])
        return out
    if base.get("zero_buyout"):
        month_orders = ceil_units(q * DAYS_MONTH)
        out.update(status="loss", profit_per_buyout=None, month_profit=-month_orders * base["loss_per_shipment"],
                   month_orders=month_orders, month_buyouts=0, warnings=["Выкуп 0 %: выручки нет, расходы на отправки остаются."],
                   rank_key=(0, -1e18))
        return out
    p = base["profit_per_buyout"]
    b = base["buyout"]
    orders_h = ceil_units(q * horizon_days)                 # заказы округляем вверх
    buyouts_h = round(orders_h * b, 9)
    units_need = ceil_units(buyouts_h)                       # закупать нужно целыми штуками
    unit = unit_money(s)
    afford = affordable(budget, unit, units_need)
    units = min(units_need, afford)
    limited = "money" if afford < units_need else None
    # доля спроса: units_need округлён вверх, поэтому units/buyouts_h может быть >1 — ограничиваем 0..1
    sold_share = min(1.0, max(0.0, units / buyouts_h)) if buyouts_h else 0
    month_orders = ceil_units(q * DAYS_MONTH)
    month_buyouts = min(month_orders * b, units * DAYS_MONTH / horizon_days) if horizon_days else 0
    month_profit = p * month_buyouts
    invested = float(units * unit)
    per_day = month_profit / DAYS_MONTH
    out.update(
        profit_per_buyout=p, margin=base["margin"], month_orders=month_orders, month_buyouts=month_buyouts,
        month_profit=month_profit, units=units, units_needed=units_need, invested=invested, limited=limited,
        roi_month=(month_profit / invested) if invested else None,
        payback_days=(invested / per_day) if per_day > 0 and invested else None,
        affordable_units=afford, demand_share_covered=sold_share, breakdown=base,
        formulas=_formulas(base),
        assumptions=["Заказы в день — прогноз продавца, не факт.",
                     f"Заказы округлены вверх: {month_orders} за {DAYS_MONTH} дн.",
                     "Невыкуп возвращается на склад: себестоимость не списывается, возврат продавцу не считаем.",
                     "Каждый товар считается отдельно с полным бюджетом (это варианты на выбор, не сумма).",
                    "Цена продавца принята за выручку продавца. " + TAX_NOTE])
    if (s.get("tax_base") or "revenue") == "manual":
        out["assumptions"].append("Ручная база задана для введённой цены и меняется пропорционально ей (стресс, безубыточная цена).")
    if limited:
        out["warnings"].append(f"Денег хватает на {afford} шт. из {units_need} по прогнозу спроса — прибыль ограничена бюджетом.")
    # безубыточность и предел рекламы
    out["breakeven_price"] = breakeven_price(s)
    out["ads_limit"] = ads_limit(s)
    out["reverse"] = reverse(s, budget, horizon_days, target)
    # стресс
    st = economics(s, price_k=1 - (num(stress.get("price_drop")) or 0) / 100,
                   buyout_d=-(num(stress.get("buyout_drop")) or 0), cost_k=1 + (num(stress.get("cost_growth")) or 0) / 100)
    if st.get("blocked") or st.get("zero_buyout"):
        out["stress_profit"] = None
    else:
        sb = st["buyout"]
        out["stress_profit"] = st["profit_per_buyout"] * min(month_orders * sb, units * DAYS_MONTH / horizon_days)
    out["status"] = "ok" if month_profit > 0 else "loss"
    out["stable"] = bool(out["stress_profit"] is not None and out["stress_profit"] > 0)
    return out


def tax_view(s: dict, e: dict, spp_info: dict) -> dict:
    """Что показать о налоге: выбранная база и, при СПП выше нуля, обе цены как разные базы."""
    kind = s.get("tax_base") or "revenue"
    rate = num(s.get("tax_rate")) or 0.0
    out = {"kind": kind, "label": TAX_BASES[kind], "rate": rate, "note": TAX_NOTE,
           "base": e.get("tax_base"), "amount": None if kind == "profit" else e.get("tax_turnover")}
    if kind == "profit":
        out["amount"] = e.get("tax_profit")
    elif spp_info.get("spp"):
        out["variants"] = [{"label": TAX_BASES[k], "base": v, "tax": v * rate / 100}
                           for k, v in (("revenue", num(s["price"])), ("buyer", spp_info["buyer_price"]))]
    return out


def _base_text(e: dict) -> str:
    if e["tax_base"] is None:
        return ""
    return f" ({e['tax_rate']:g} % от базы {e['tax_base']:.2f}: {TAX_BASES[e['tax_base_kind']]})"


def _formulas(e: dict) -> list[str]:
    f = [f"Цена {e['price']:.2f} − комиссия {e['commission']:.2f} − налог с оборота {e['tax_turnover']:.2f}{_base_text(e)} − себестоимость {e['cost']:.2f}"
         f" − упаковка {e['pack']:.2f} − прочее {e['other']:.2f} − приёмка {e['acceptance']:.2f} − хранение {e['storage']:.2f}",
         f"Отправок на выкуп: 1 / {e['buyout']:.2f} = {e['orders_per_buyout']:.2f}; на отправку: доставка {e['forward']:.2f} + реклама {e['ads']:.2f}"
         f" + сборка {e['handling']:.2f}; на невыкуп: обратная доставка {e['reverse']:.2f}",
         f"Расходы на отправки на один выкуп = {e['shipping_per_buyout']:.2f}",
         f"Налог с прибыли {e['tax_profit']:.2f}; прибыль на выкуп = {e['profit_per_buyout']:.2f}"]
    return f


def breakeven_price(s: dict) -> Optional[float]:
    """Цена, при которой прибыль на выкуп = 0 (при заданных остальных). Налог с прибыли в нуле не берётся."""
    if economics(s)["blocked"]:
        return None
    lo, hi = 0.01, max(num(s["price"]) * 20, 1000.0)
    f = lambda x: (economics({**s, "price": x}).get("profit_before_tax"))
    if f(hi) is None or f(hi) < 0:
        return None
    for _ in range(80):
        mid = (lo + hi) / 2
        if (f(mid) or 0) >= 0:
            hi = mid
        else:
            lo = mid
    return ceil_units(hi * 100) / 100       # вверх до копейки: ниже этой цены уже убыток


def ads_limit(s: dict) -> Optional[float]:
    """Предел рекламы ₽ на отправку: прибыль до налога на выкуп = 0."""
    e = economics({**s, "ads": 0, "ads_pct": None})
    if e["blocked"] or e.get("zero_buyout"):
        return None
    # вниз до копейки: больше этой суммы уже убыток
    return math.floor(round(max(e["profit_before_tax"] / e["orders_per_buyout"], 0) * 100, 7)) / 100


def _plan_profit(s: dict, cost: float, budget: Optional[float], horizon_days: int) -> Optional[tuple]:
    """Прибыль в месяц при закупке cost: та же логика, что в evaluate. budget=None — без ограничения бюджетом.
    Возвращает (прибыль в месяц, штук куплено, штук нужно, штук по карману) или None, если считать нечего."""
    e = economics({**s, "cost": cost})
    if e["blocked"] or e.get("zero_buyout") or horizon_days <= 0:
        return None
    q, b = num(s["orders_per_day"]), e["buyout"]
    buyouts_h = ceil_units(q * horizon_days) * b
    need = ceil_units(buyouts_h)
    afford = need if budget is None else affordable(budget, unit_money({**s, "cost": cost}), need)
    units = min(need, afford)
    mb = min(ceil_units(q * DAYS_MONTH) * b, units * DAYS_MONTH / horizon_days)
    return e["profit_per_buyout"] * mb, units, need, afford


def _search_cost(ok, hi_cents: int) -> Optional[float]:
    """Наибольшая закупка в копейках, для которой ok(cost) истинно (ok не растёт с ростом закупки)."""
    if hi_cents < 0 or not ok(0.0):
        return None
    lo, hi = 0, hi_cents
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if ok(mid / 100):
            lo = mid
        else:
            hi = mid - 1
    return lo / 100


def _max_cost_budget(s: dict, budget: float, horizon_days: int, target: float) -> tuple:
    def ok(c):
        r = _plan_profit(s, c, budget, horizon_days)
        return r is not None and r[0] >= target and r[0] > 0
    price = num(s["price"])
    if _plan_profit(s, 0.0, budget, horizon_days) is None:
        return None, "Нулевой выкуп или не хватает данных: допустимую закупку посчитать нельзя."
    c = _search_cost(ok, int(math.floor(price * 100)))
    if c is None:
        free = _plan_profit(s, 0.0, None, horizon_days)
        if free is not None and free[0] >= target:
            return None, "Цель недостижима при этом бюджете даже с нулевой закупкой: денег не хватает на нужный объём."
        return None, "При этих ценах и расходах цель недостижима даже при нулевой закупке."
    return c, ""


def _max_cost_no_budget(s: dict, target: float) -> Optional[float]:
    def ok(c):
        r = _plan_profit(s, c, None, DAYS_MONTH)
        return r is not None and r[0] >= target and r[0] > 0
    if _plan_profit(s, 0.0, None, DAYS_MONTH) is None:
        return None
    return _search_cost(ok, int(math.floor(num(s["price"]) * 100)))


def reverse(s: dict, budget: float, horizon_days: int, target: float) -> dict:
    """Какая закупочная цена допустима и сколько заказов в день нужно для цели по прибыли в месяц."""
    if not target or target <= 0:
        return {"enabled": False}
    e = economics(s)
    q = num(s["orders_per_day"])
    b = e["buyout"]
    res: dict = {"enabled": True, "target": target}
    month_buyouts = ceil_units(q * DAYS_MONTH) * b
    t = (num(s["tax_rate"]) or 0) / 100 if (s.get("tax_base") == "profit") else 0.0
    # допустимая закупка: ищем прямым расчётом (тем же, что в evaluate), с бюджетом, целыми штуками, упаковкой и налогом
    res["max_cost"], res["max_cost_note"] = _max_cost_budget(s, budget, horizon_days, target)
    res["max_cost_basis"] = "с учётом бюджета, горизонта, целых штук, упаковки, спроса, выкупа и налога"
    res["max_cost_no_budget"] = _max_cost_no_budget(s, target)   # теоретический предел без бюджета — отдельно
    res["max_cost_no_budget_note"] = "Теоретический предел без ограничения бюджетом: сколько можно платить, если денег хватает на весь спрос."
    # сколько заказов в день нужно при текущей закупке
    if e.get("profit_per_buyout") and e["profit_per_buyout"] > 0 and b > 0:
        # всё на Decimal: цель ровно на границе даёт N штук, цель + 0,01 ₽ — уже N + 1
        bn = ceil_dec(_dec(target) / _dec9(e["profit_per_buyout"]))
        res["buyouts_per_month"] = bn
        res["orders_per_day"] = ceil_dec(Decimal(bn) / _dec9(b) / DAYS_MONTH * 100) / 100
        need_units = ceil_dec(Decimal(bn) * horizon_days / DAYS_MONTH)
        need_money = need_units * unit_money(s)
        res["money_needed"] = round(float(need_money), 2)
        res["enough_money"] = need_money <= _dec(budget)
        res["enough_demand"] = res["orders_per_day"] <= q
    else:
        res["orders_per_day"] = None
        res["note"] = "Товар убыточен: сколько бы ни продавали, цели не достичь."
    return res


def compare(common: dict, items: list[dict], budget: float, horizon_days: int, target: float, stress: Optional[dict] = None) -> dict:
    """Сравнение: у каждого товара свой расчёт при одном бюджете, затем ранжирование."""
    stress = stress or {}
    if budget is None or budget <= 0 or horizon_days is None or horizon_days <= 0:
        return {"error": "Укажите бюджет и горизонт закупки больше нуля", "items": []}
    rows = [evaluate(common, it, budget, int(horizon_days), num(target) or 0, stress) for it in items]
    # порядок: прибыльные и устойчивые → прибыльные неустойчивые → убыточные → без данных
    def key(r):
        if r["status"] == "no_data":
            return (3, 0)
        if r["status"] == "loss":
            return (2, -(r.get("month_profit") or 0))
        return (0 if r.get("stable") else 1, -(r["month_profit"]))
    ranked = sorted(rows, key=key)
    for i, r in enumerate(ranked, 1):
        r["rank"] = i if r["status"] in ("ok",) else None
    ok = [r for r in ranked if r["status"] == "ok"]
    missing = [r["name"] for r in rows if r["status"] == "no_data"]
    if missing:
        verdict = {"kind": "incomplete", "text": "Не хватает данных по: " + ", ".join(missing) + ". Пока им нельзя дать оценку."}
        if ok:
            verdict["text"] += f" Среди остальных лучший по прибыли в бюджете — «{ok[0]['name']}», но выбор неполный."
    elif not ok:
        verdict = {"kind": "all_loss", "text": "Все варианты убыточны при заданных допущениях. Закупать не рекомендуем."}
    else:
        top = ok[0]
        why = f"«{top['name']}»: {top['month_profit']:.0f} в месяц при вложении {top['invested']:.0f}"
        if not top.get("stable"):
            why += "; при стресс-сценарии прибыль уходит в минус — выбор рискованный"
        if top.get("limited"):
            why += "; прибыль ограничена бюджетом"
        verdict = {"kind": "leader", "leader": top["name"], "text": why}
    return {"items": ranked, "verdict": verdict, "budget": budget, "horizon_days": horizon_days,
            "note": "Это расчёт по допущениям продавца и справочным ставкам. Проверен на синтетике, не гарантия результата."}


def forecast_vs_fact(forecast_orders_day: Optional[float], fact_orders: Optional[float], fact_days: int) -> dict:
    """Прогноз рядом с фактом привязанного SKU. Допущение не перезаписываем."""
    if not fact_days or fact_orders is None:
        return {"available": False}
    f = fact_orders / fact_days
    return {"available": True, "fact_per_day": round(f, 2), "forecast_per_day": forecast_orders_day,
            "delta_pct": None if not forecast_orders_day else round((f - forecast_orders_day) / forecast_orders_day * 100, 1)}
