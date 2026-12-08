"""Правила автоисключения поисковых кластеров. Чистая логика без сети и БД.

Конфигурация (хранится как JSON на кабинет):
{
  "enabled": true,
  "rules": [                       # правила объединяются через ИЛИ
    {"conditions": [               # условия внутри правила — через И
        {"metric": "views", "min": 500},
        {"metric": "ctr", "max": 1.0}],
     "words_any": []}              # и/или: кластер содержит любое из слов
  ],
  "no_order_spend_factor": 2.0,    # 0 — выключено; иначе: заказов нет, а потрачено
                                   # больше N допустимых стоимостей заказа
  "keep_words": [],                # кластеры с этими словами не исключаются никогда
  "relative_cr_factor": 3.0,       # 0 — выключено; иначе: конверсия клик→заказ кластера ниже
                                   # средней по товару в кампании в N раз (как у XWAY)
  "relative_min_clicks": 30        # с какого числа кликов кластеру можно верить
}
Границы min и max включаются. Метрика, которую нельзя посчитать (деление на ноль),
условию не соответствует.
"""
from dataclasses import dataclass
from typing import Optional

DEFAULT_CONFIG = {
    "enabled": True,
    "rules": [{"conditions": [{"metric": "views", "min": 500},
                              {"metric": "ctr", "max": 1.0}], "words_any": []}],
    "no_order_spend_factor": 2.0,
    "keep_words": [],
    "relative_cr_factor": 3.0,
    "relative_min_clicks": 30,
}

METRICS = {
    "views": "Показы", "clicks": "Клики", "atbs": "Корзины", "orders": "Заказы",
    "spend": "Расход, ₽", "ctr": "CTR, %", "cpc": "CPC, ₽",
    "cart_cost": "Стоимость корзины, ₽", "order_cost": "Стоимость заказа, ₽",
    "click_to_cart": "Клик → корзина, %", "click_to_order": "Клик → заказ, %",
}


@dataclass
class Cluster:
    norm_query: str
    views: int = 0
    clicks: int = 0
    atbs: int = 0
    orders: int = 0
    spend: float = 0.0


def _ratio(a: float, b: float, k: float = 1.0) -> Optional[float]:
    return a / b * k if b else None


def metric(c: Cluster, name: str) -> Optional[float]:
    if name in ("views", "clicks", "atbs", "orders", "spend"):
        return float(getattr(c, name))
    return {
        "ctr": _ratio(c.clicks, c.views, 100),
        "cpc": _ratio(c.spend, c.clicks),
        "cart_cost": _ratio(c.spend, c.atbs),
        "order_cost": _ratio(c.spend, c.orders),
        "click_to_cart": _ratio(c.atbs, c.clicks, 100),
        "click_to_order": _ratio(c.orders, c.clicks, 100),
    }.get(name)


def _has_word(query: str, words) -> Optional[str]:
    q = query.lower()
    for w in words or []:
        w = str(w).strip().lower()
        if w and w in q:
            return w
    return None


def _fmt(v: float) -> str:
    return f"{v:.2f}".rstrip("0").rstrip(".")


def _times(x: float) -> str:
    """«в 2,5 раза», «в 3 раза», «в 5 раз»."""
    x = round(x, 1)
    if x != int(x):
        return f"{_fmt(x).replace('.', ',')} раза"
    n = int(x)
    return f"{n} раза" if n % 10 in (2, 3, 4) and n % 100 not in (12, 13, 14) else f"{n} раз"


def _rule_reason(c: Cluster, rule: dict) -> Optional[str]:
    conditions = rule.get("conditions") or []
    words = rule.get("words_any") or []
    if not conditions and not words:
        return None  # пустое правило ничего не исключает
    parts = []
    for cond in conditions:
        value = metric(c, cond.get("metric", ""))
        if value is None:
            return None
        lo, hi = cond.get("min"), cond.get("max")
        if lo is not None and value < lo:
            return None
        if hi is not None and value > hi:
            return None
        parts.append(f"{METRICS.get(cond['metric'], cond['metric'])}: {_fmt(value)}")
    if words:
        word = _has_word(c.norm_query, words)
        if word is None:
            return None
        parts.append(f"содержит «{word}»")
    return ", ".join(parts)


def _list(value, what: str) -> list:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError(f"{what}: нужен список")
    return value


def _number(value, what: str) -> Optional[float]:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise ValueError(f"{what}: нужно число")
    try:
        x = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{what}: нужно число") from None
    if x != x or x in (float("inf"), float("-inf")):
        raise ValueError(f"{what}: нужно конечное число")
    return x


def _words(value, what: str) -> list[str]:
    return [str(w).strip() for w in _list(value, what) if isinstance(w, (str, int, float)) and str(w).strip()]


def validate(config: dict) -> dict:
    """Приводит конфигурацию к ожидаемому виду, бросает ValueError на мусоре
    (в том числе на неверных типах — иначе сервер отвечал 500)."""
    if not isinstance(config, dict):
        raise ValueError("Конфигурация должна быть объектом")
    rules = []
    for rule in _list(config.get("rules"), "Правила"):
        if not isinstance(rule, dict):
            raise ValueError("Каждое правило должно быть объектом")
        conditions = []
        for cond in _list(rule.get("conditions"), "Условия правила"):
            if not isinstance(cond, dict):
                raise ValueError("Каждое условие должно быть объектом")
            metric = cond.get("metric")
            if not isinstance(metric, str) or metric not in METRICS:
                raise ValueError(f"Неизвестная метрика: {metric}")
            lo, hi = _number(cond.get("min"), "Нижняя граница"), _number(cond.get("max"), "Верхняя граница")
            if lo is None and hi is None:
                raise ValueError("У условия нужна хотя бы одна граница")
            conditions.append({"metric": metric, "min": lo, "max": hi})
        words = _words(rule.get("words_any"), "Слова правила")
        if conditions or words:
            rules.append({"conditions": conditions, "words_any": words})
    factor = _number(config.get("no_order_spend_factor"), "Множитель расхода без заказов") or 0.0
    if factor < 0:
        raise ValueError("Множитель расхода без заказов не может быть отрицательным")
    rel = _number(config.get("relative_cr_factor", DEFAULT_CONFIG["relative_cr_factor"]),
                  "Конверсия ниже средней, во сколько раз") or 0.0
    if rel < 0 or 0 < rel < 1:
        raise ValueError("Конверсия ниже средней: 0 (выключено) или число от 1")
    rel_clicks = _number(config.get("relative_min_clicks", DEFAULT_CONFIG["relative_min_clicks"]),
                         "Кликов для оценки конверсии") or 0.0
    if rel_clicks < 1:
        raise ValueError("Кликов для оценки конверсии — от 1")
    return {
        "enabled": bool(config.get("enabled", True)),
        "rules": rules,
        "no_order_spend_factor": factor,
        "keep_words": _words(config.get("keep_words"), "Слова-исключения"),
        "relative_cr_factor": rel,
        "relative_min_clicks": int(rel_clicks),
    }


def evaluate(c: Cluster, config: dict, allowed_cpo: Optional[float] = None,
             avg_cr: Optional[float] = None) -> Optional[str]:
    """Причина исключения кластера или None, если его надо оставить.

    allowed_cpo — сколько можно потратить на один заказ по экономике товара, ₽.
    avg_cr — средняя конверсия клик→заказ по всем кластерам товара в кампании (0..1).
    """
    if not config.get("enabled", True):
        return None
    if _has_word(c.norm_query, config.get("keep_words")):
        return None
    factor = config.get("no_order_spend_factor") or 0
    if factor and allowed_cpo and c.orders == 0 and c.spend >= factor * allowed_cpo:
        return (f"Потрачено {_fmt(c.spend)} ₽ без заказов — больше {_fmt(factor)} допустимых "
                f"стоимостей заказа ({_fmt(allowed_cpo)} ₽)")
    rel = config.get("relative_cr_factor") or 0
    if rel and avg_cr and c.clicks >= (config.get("relative_min_clicks") or 1):
        cr = c.orders / c.clicks
        if cr * rel < avg_cr:
            how = "ни одного заказа" if cr == 0 else f"конверсия {_fmt(cr * 100)} %, в {_times(avg_cr / cr)}"
            return (f"{c.clicks} кликов: {how} ниже средней по товару ({_fmt(avg_cr * 100)} %)"
                    if cr else f"{c.clicks} кликов и {how}, а средняя конверсия по товару {_fmt(avg_cr * 100)} %")
    for i, rule in enumerate(config.get("rules") or [], 1):
        reason = _rule_reason(c, rule)
        if reason:
            return f"Правило {i}: {reason}"
    return None
