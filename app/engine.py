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
