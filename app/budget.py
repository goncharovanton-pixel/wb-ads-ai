"""Автопополнение бюджета кампаний. Решение считает код: порог, порция, лимит в сутки, деньги на источнике.

Методы WB (спецификация 08-promotion, 12.2026):
- POST /api/advert/v2/budget — остаток бюджета кампаний (статусы 4, 9, 11);
- GET /adv/v1/balance — счёт (balance), баланс взаиморасчёта из будущих продаж (net), бонусы (bonus);
- POST /adv/v1/budget/deposit?id= — {"sum", "type": 0 счёт / 1 баланс / 3 бонусы, "return": true}, минимум 1000 ₽.
Оплата с баланса (type 1) потом приходит в отчёт о реализации как удержание «ВБ.Продвижение».
"""
from typing import Optional

MIN_DEPOSIT = 1000  # ₽, ответ WB «minimum deposit amount is 1000»
SOURCES = {0: ("Счёт", "balance"), 1: ("Баланс", "net"), 3: ("Бонусы", "bonus")}
TOPUP_STATUSES = (4, 9, 11)  # готова к запуску, активна, пауза — у остальных бюджета нет


def available(balance: dict, source: int) -> Optional[float]:
    """Сколько денег на выбранном источнике; None — WB не вернул поле."""
    field = SOURCES.get(source, (None, None))[1]
    v = (balance or {}).get(field) if field else None
    return float(v) if v is not None else None


def plan_topup(rule: dict, budget: Optional[float], topped_today: float,
               money: Optional[float]) -> tuple[int, str]:
    """Сколько пополнить сейчас (₽, 0 — не пополнять) и почему.

    rule: enabled, threshold, amount, daily_cap, source. budget — текущий остаток кампании,
    topped_today — сколько уже пополнено за сутки МСК (включая пробные пополнения в DRY_RUN),
    money — сколько есть на источнике.
    """
    if not rule.get("enabled"):
        return 0, "автопополнение выключено"
    if budget is None:
        return 0, "WB не вернул бюджет кампании"
    threshold = float(rule.get("threshold") or 0)
    if budget >= threshold:
        return 0, f"бюджет {budget:.0f} ₽ не ниже порога {threshold:.0f} ₽"
    portion = max(int(round(float(rule.get("amount") or 0))), MIN_DEPOSIT)
    left = int(float(rule.get("daily_cap") or 0) - topped_today)
    if left < MIN_DEPOSIT:
        return 0, f"лимит пополнений за сутки исчерпан: уже {topped_today:.0f} из {float(rule.get('daily_cap') or 0):.0f} ₽"
    portion = min(portion, left)
    if money is None:  # баланс неизвестен (WB не вернул поле): вслепую не пополняем
        return 0, f"баланс источника «{SOURCES.get(int(rule.get('source', 1)), ('?',))[0]}» неизвестен — не пополняем"
    if money < portion:
        return 0, f"на источнике «{SOURCES.get(int(rule.get('source', 1)), ('?',))[0]}» {money:.0f} ₽, нужно {portion} ₽"
    return portion, (f"бюджет {budget:.0f} ₽ ниже порога {threshold:.0f} ₽: пополнить на {portion} ₽ "
                     f"(за сутки будет {topped_today + portion:.0f} из {float(rule.get('daily_cap') or 0):.0f} ₽)")


def check_rule(rule: dict) -> Optional[str]:
    """Ошибка в настройке или None."""
    if int(rule.get("source", -1)) not in SOURCES:
        return "Источник пополнения: 0 — счёт, 1 — баланс, 3 — бонусы"
    if float(rule.get("amount") or 0) < MIN_DEPOSIT:
        return f"Порция пополнения — не меньше {MIN_DEPOSIT} ₽ (минимум WB)"
    if float(rule.get("daily_cap") or 0) < float(rule.get("amount") or 0):
        return "Лимит в сутки должен быть не меньше порции"
    if float(rule.get("threshold") or 0) < 0:
        return "Порог не может быть отрицательным"
    return None
