"""Движок ставок. Чистая логика без сети и БД: на входе цифры, на выходе решение.

Все ставки в рублях: CPM за 1000 показов, CPC за клик.
"""
from dataclasses import dataclass, replace
from typing import Optional


@dataclass
class Stats:
    views: int = 0
    clicks: int = 0
    orders: int = 0
    spend: float = 0.0     # расход на рекламу, ₽
    revenue: float = 0.0   # сумма заказов с рекламы, ₽


@dataclass
class Rule:
    mode: str = "drr"            # "drr" — держим целевой ДРР; "profit" — тратим долю маржи
    target_drr: float = 10.0     # %, расход / выкупленная выручка
    profit_share: float = 30.0   # %, какую долю маржи готовы отдать рекламе
    max_cpm: float = 600.0       # потолок ставки CPM, ₽
    max_cpc: float = 30.0        # потолок ставки CPC, ₽
    step_pct: float = 15.0       # максимум изменения ставки за один цикл, %
    min_clicks: int = 30         # до этого числа кликов конверсии не верим
    min_views: int = 3000        # столько показов без кликов — карточка не цепляет
    low_stock_days: float = 5.0  # при остатке меньше N дней режем ставку


@dataclass
class Economics:
    margin: Optional[float] = None      # прибыль с единицы до рекламы, ₽
    buyout_pct: float = 100.0           # процент выкупа
    stock_days: Optional[float] = None  # на сколько дней хватит остатка


@dataclass
class Result:
    new_bid: Optional[float]  # None — ставку не трогаем
    reason: str
    target: Optional[float] = None  # расчётная «справедливая» ставка


def _round(bid: float, payment_type: str) -> float:
    return round(bid, 2) if payment_type == "cpc" else float(round(bid))


def decide(payment_type: str, bid: float, min_bid: Optional[float],
           stats: Stats, rule: Rule, eco: Economics) -> Result:
    cap = rule.max_cpc if payment_type == "cpc" else rule.max_cpm
    floor = min_bid or 0.0
    step = rule.step_pct / 100.0

    if floor > cap:
        return Result(None, f"Минимальная ставка WB {floor:g} ₽ выше вашего потолка {cap:g} ₽ — "
                            f"поднимите потолок или остановите кампанию")

    def move(target: float, reason: str) -> Result:
        new = target
        if bid > 0:  # не дёргаем ставку резче, чем на шаг за цикл
            new = max(bid * (1 - step), min(bid * (1 + step), new))
        new = _round(max(floor, min(cap, new)), payment_type)
        if bid > 0 and abs(new - bid) / bid < 0.03:
            return Result(None, f"Ставка уже близка к расчётной ({target:.2f} ₽)", target)
        return Result(new, reason, target)

    if eco.stock_days is not None and eco.stock_days < rule.low_stock_days:
        return move(floor if floor > 0 else bid * (1 - step),
                    f"Остатка хватит на {eco.stock_days:g} дн. — снижаем, чтобы не уйти в ноль")

    if rule.mode == "profit" and eco.margin is not None and eco.margin <= 0:
        return move(floor if floor > 0 else bid * (1 - step),
                    f"До рекламы товар убыточен (маржа {eco.margin:g} ₽ с единицы) — ставка на минимум. "
                    f"Проверьте цену и себестоимость")

    if stats.clicks < rule.min_clicks:
        if stats.views >= rule.min_views:
            return move(bid * (1 - step),
                        f"{stats.views} показов и всего {stats.clicks} кликов — слабый CTR, снижаем")
        return Result(None, f"Мало данных: {stats.clicks} кликов из {rule.min_clicks} нужных")

    if stats.orders == 0:
        return move(bid * (1 - step), f"{stats.clicks} кликов без заказов — снижаем")

    cr = stats.orders / stats.clicks
    buyout = max(0.0, min(100.0, eco.buyout_pct)) / 100.0
    note = ""
    if rule.mode == "profit" and eco.margin is not None:
        per_click = cr * eco.margin * buyout * rule.profit_share / 100.0
        basis = f"маржа {eco.margin:g} ₽, отдаём рекламе {rule.profit_share:g}%"
    else:
        if rule.mode == "profit":
            note = " (маржа не заполнена — считаю по ДРР)"
        if stats.revenue <= 0:
            return Result(None, "Есть заказы, но нет суммы заказов в статистике — пропускаю")
        aov = stats.revenue / stats.orders
        per_click = cr * aov * buyout * rule.target_drr / 100.0
        basis = f"средний чек {aov:.0f} ₽, цель ДРР {rule.target_drr:g}%"

    if payment_type == "cpc":
        target = per_click
    else:
        if stats.views <= 0:
            return Result(None, "Нет показов в статистике — пропускаю")
        target = per_click * (stats.clicks / stats.views) * 1000.0

    return move(target, f"CR {cr * 100:.1f}%, выкуп {buyout * 100:.0f}%, {basis}{note}")


def allowed_cpo(rule: Rule, eco: Economics, aov: Optional[float]) -> Optional[float]:
    """Сколько можно потратить на один заказ, ₽. aov — средний чек товара, если известен."""
    buyout = max(0.0, min(100.0, eco.buyout_pct)) / 100.0
    if rule.mode == "profit" and eco.margin is not None:
        return eco.margin * buyout * rule.profit_share / 100.0
    if aov:
        return aov * buyout * rule.target_drr / 100.0
    return None


# Стратегия товара — поправка к стратегии магазина. Ключ -> (название, что меняет).
STRATEGIES = {
    "balance":   ("Баланс", "Цели магазина без поправок. Подходит большинству товаров."),
    "launch":    ("Запуск новинки", "Цель по расходу в 1,5 раза мягче, решения принимаются по "
                                    "половине обычных кликов, шаг ставки в 1,5 раза больше."),
    "growth":    ("Рост позиций", "Цель по расходу в 2 раза мягче и двойной шаг ставки: "
                                  "быстрее набираем показы ценой прибыли."),
    "hold":      ("Удержание", "Цели магазина, но ставка меняется вдвое осторожнее."),
    "clearance": ("Распродажа остатков", "Цель по расходу в 1,5 раза мягче, защита от малого "
                                         "остатка отключена."),
}


def product_rule(rule: Rule, strategy: Optional[str], target_drr: Optional[float],
                 margin: Optional[float]) -> Rule:
    """Правило для конкретного товара. Своя цель ДРР важнее всего; иначе, если маржа до рекламы
    посчитана из себестоимости, ставка считается от прибыли; иначе — общая цель магазина."""
    r = apply_strategy(rule, strategy)
    if target_drr is not None:
        r.mode, r.target_drr = "drr", max(0.0, min(100.0, target_drr))
    elif margin is not None:
        r.mode = "profit"
    return r


def apply_strategy(rule: Rule, name: Optional[str]) -> Rule:
    r = replace(rule)
    if name == "launch":
        r.target_drr, r.profit_share = r.target_drr * 1.5, r.profit_share * 1.5
        r.min_clicks, r.step_pct = max(10, r.min_clicks // 2), r.step_pct * 1.5
    elif name == "growth":
        r.target_drr, r.profit_share, r.step_pct = r.target_drr * 2, r.profit_share * 2, r.step_pct * 2
    elif name == "hold":
        r.step_pct = max(5.0, r.step_pct / 2)
    elif name == "clearance":
        r.target_drr, r.profit_share, r.low_stock_days = r.target_drr * 1.5, r.profit_share * 1.5, 0.0
    r.target_drr, r.profit_share = min(100.0, r.target_drr), min(100.0, r.profit_share)
    r.step_pct = min(50.0, r.step_pct)
    return r


# ---------- темп дневного бюджета (по замеру XWAY, docs/xway.md) ----------
# Бюджет — главный регулятор: ставка растёт, пока расход отстаёт от плана на этот час и есть
# куда расти, и откатывается, когда расход обгоняет план. Шаг 3–15 %, как у XWAY.

# Вес каждого часа суток (МСК) в дневном расходе. Гипотеза по активности покупателей WB:
# ночью мало, пик вечером. Позже заменить кривой заказов самого магазина.
HOUR_WEIGHTS = (1.2, 0.7, 0.4, 0.3, 0.3, 0.5, 1.0, 1.8, 2.8, 3.6, 4.2, 4.6,
                4.8, 4.9, 4.9, 4.9, 5.0, 5.2, 5.4, 5.7, 6.0, 5.8, 4.8, 3.0)
PACE_LAG = 0.85    # расход ниже 85 % плана — поднимаем
PACE_AHEAD = 1.10  # выше 110 % плана — снижаем
PACE_MIN_STEP = 0.03


def plan_share(hour: int, minute: int = 0) -> float:
    """Какую долю дневного бюджета по плану пора потратить к этому времени (0..1)."""
    hour, minute = max(0, min(23, hour)), max(0, min(59, minute))
    done = sum(HOUR_WEIGHTS[:hour]) + HOUR_WEIGHTS[hour] * minute / 60.0
    return done / sum(HOUR_WEIGHTS)


def over_limit(spent: float, limit: Optional[float]) -> bool:
    """Жёсткий лимит дневного расхода: достигнут или превышен. Это не целевой темп (`pace`):
    темп — ориентир на день, лимит — граница, после которой ставку не поднимаем и не пополняем."""
    return bool(limit) and spent >= limit


def pace(payment_type: str, bid: float, min_bid: Optional[float], rule: Rule,
         budget: float, spent_today: float, share: float, ceiling: Optional[float] = None) -> Result:
    """Ставка по темпу расхода дневного бюджета товара.

    ceiling — потолок по экономике товара (расчётная ставка из decide), если данных для неё хватает.
    """
    floor = min_bid or 0.0
    cap = rule.max_cpc if payment_type == "cpc" else rule.max_cpm
    if floor > cap:  # конфликт минимума WB и потолка владельца: ничего не меняем, объясняем
        return Result(None, f"Минимальная ставка WB {floor:g} ₽ выше вашего потолка {cap:g} ₽ — "
                            f"ставку не меняем: поднимите потолок или остановите кампанию")
    by_economy = ceiling is not None and ceiling < cap
    top = max(floor, min(cap, ceiling) if ceiling is not None else cap)
    plan = budget * share
    info = f"потрачено {spent_today:.0f} из {budget:g} ₽, по плану к этому часу {plan:.0f} ₽"

    def to(new: float, reason: str) -> Result:
        new = _round(max(floor, min(top, new)), payment_type)
        return Result(None if new == bid else new, reason, top)

    if spent_today >= budget:
        if bid <= floor:
            return Result(None, f"Дневной бюджет исчерпан ({info}), ставка уже на минимуме")
        return to(floor, f"Дневной бюджет исчерпан ({info}) — ставка на минимум")
    if bid > top:
        return to(top, f"Ставка выше потолка {top:g} ₽" + (" по экономике товара" if by_economy else "")
                  + " — опускаем")
    if plan < budget * 0.02:
        return Result(None, "Начало суток: по плану расход ещё почти нулевой")
    ratio = spent_today / plan
    pct = min(rule.step_pct / 100.0, max(PACE_MIN_STEP, abs(1 - ratio) * 0.5))
    if ratio < PACE_LAG:
        if bid >= top:
            return Result(None, f"Расход отстаёт от плана ({info}), но ставка уже на потолке {top:g} ₽"
                                + (" по экономике товара" if by_economy else ""), top)
        return to(bid * (1 + pct), f"Расход отстаёт от плана: {info} — поднимаем на {pct * 100:.0f}%")
    if ratio > PACE_AHEAD:
        if bid <= floor:
            return Result(None, f"Расход обгоняет план ({info}), но ставка уже на минимуме", top)
        return to(bid * (1 - pct), f"Расход обгоняет план: {info} — снижаем на {pct * 100:.0f}%")
    return Result(None, f"Расход идёт по плану ({info})", top)


# ---------- раздельная оценка зон ----------

def split_zones(total: Stats, search: Optional[Stats], zones: list[str]) -> dict[str, Stats]:
    """Статистика кампании по зонам. WB отдаёт её общей на кампанию, но статистика поисковых
    кластеров — это поиск, значит рекомендации = всё остальное. Без кластеров — {}: делить нечем."""
    if set(zones) != {"search", "recommendations"}:
        return {z: total for z in zones}
    if search is None:
        return {}
    s = Stats(min(search.views, total.views), min(search.clicks, total.clicks),
              min(search.orders, total.orders), min(search.spend, total.spend))
    share = s.orders / total.orders if total.orders else 0.0
    s.revenue = total.revenue * share
    r = Stats(total.views - s.views, total.clicks - s.clicks, total.orders - s.orders,
              round(total.spend - s.spend, 2), total.revenue - s.revenue)
    return {"search": s, "recommendations": r}


def idle_zone(zone: Stats, other_zones_orders: int, rule: Rule) -> bool:
    """Зона набрала достаточно кликов без единого заказа, а у товара в другой зоне заказы есть:
    её ставку — на минимум, бюджет уйдёт в зону с заказами."""
    return zone.orders == 0 and zone.clicks >= rule.min_clicks and other_zones_orders > 0
