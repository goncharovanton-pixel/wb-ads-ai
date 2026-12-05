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


async def advise(items: list[dict], decisions: list[dict], rule: dict) -> str:
    payload = json.dumps({"rule": _clean([rule])[0], "items": _clean(items[:150]), "decisions": _clean(decisions[:150])},
                         ensure_ascii=False, default=str)
    return await llm.chat(SYSTEM, [{"role": "user", "content": payload}])
