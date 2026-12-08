"""ИИ-советник по рекламе: объясняет картину по кабинету человеческим языком.

Ставки считает движок правил (engine.py), а не языковая модель: деньги должны
тратиться по проверяемой формуле. Модель только читает цифры и советует.
"""
import json

from . import llm

SYSTEM = (
    "Ты аналитик рекламы на Wildberries. Тебе дают строки «кампания × товар × зона» со "
    "статистикой, текущие правила и решения движка ставок. Кратко, по-русски: что работает, "
    "что сливает бюджет, какие 3–5 действий сделать в первую очередь (ставки, карточка, "
    "остатки, экономика). Опирайся только на данные из сообщения, цифры не выдумывай. "
    "Товар называй артикулом WB (nm_id), кампанию — её номером в WB (advert_id)."
)

# Внутренние номера строк базы модели не нужны: она начинает ссылаться на них,
# а в кабинете WB таких номеров нет.
_INTERNAL = ("id", "seller_id")


def _clean(rows: list[dict]) -> list[dict]:
    return [{k: v for k, v in r.items() if k not in _INTERNAL} for r in rows]


DRR_SYSTEM = (
    "Ты финансовый менеджер магазина на Wildberries. Сервис уже посчитал юнит-экономику каждого товара "
    "из финансового отчёта WB и себестоимости: price — средняя цена продажи, margin_unit — прибыль с "
    "единицы до рекламы, breakeven_drr — ДРР, при котором реклама съедает всю прибыль, recommended_drr — "
    "расчётная цель (доля прибыли profit_share отдаётся рекламе), fact_drr — фактический ДРР за 30 дней, "
    "abc — вклад в выручку, stock_days — на сколько дней хватит остатка, buyout_pct — выкуп. "
    "Задача: предложить владельцу цель ДРР по товарам. Правила: 1) цифры бери только из данных, "
    "ничего не выдумывай; 2) цель не выше breakeven_drr, кроме осознанного запуска новинки — тогда так и "
    "скажи и назови срок; 3) товары A с запасом остатка можно вести смелее, при stock_days < 7 — реклама "
    "не нужна, нужна поставка; 4) убыточные до рекламы (margin_unit ≤ 0) — рекламу на минимум и "
    "пересмотреть цену или себестоимость; 5) товары без себестоимости перечисли отдельно одной строкой. "
    "Формат: короткий вывод (2–3 предложения), затем таблица «Артикул WB | артикул продавца | факт ДРР | "
    "безубыточный | предлагаю | почему» по 15–25 самым важным товарам, затем 3 главных действия. По-русски."
)


async def drr_advice(rows: list[dict], profit_share: float) -> str:
    keep = ("nm_id", "article", "abc", "revenue", "units", "price", "cost_price", "margin_unit", "margin_pct",
            "breakeven_drr", "recommended_drr", "fact_drr", "manual_drr", "stock_days", "buyout_pct")
    data = [{k: r.get(k) for k in keep} for r in rows[:120]]
    payload = json.dumps({"profit_share": profit_share, "products": data}, ensure_ascii=False, default=str)
    return await llm.chat(DRR_SYSTEM, [{"role": "user", "content": payload}], max_tokens=3000)


async def advise(items: list[dict], decisions: list[dict], rule: dict) -> str:
    payload = json.dumps({"rule": _clean([rule])[0], "items": _clean(items[:150]), "decisions": _clean(decisions[:150])},
                         ensure_ascii=False, default=str)
    return await llm.chat(SYSTEM, [{"role": "user", "content": payload}])
