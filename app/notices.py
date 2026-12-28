"""Уведомления панели: ограничения WB, сбои обновления, замечания подключения — спокойным языком.
Вместо красных надписей на страницах: колокольчик в шапке. Чистая логика + сбор по кабинету."""
import re
import time
from datetime import datetime, timedelta, timezone

from . import wb_client

MSK = timezone(timedelta(hours=3))
# группа лимита WB -> раздел, как его видит продавец
SECTIONS = [
    (("adverts", "fullstats", "count", "min_bids", "set_bids", "start", "pause", "save_ad", "auction_nms"), "Реклама"),
    (("balance", "budgets", "deposit"), "Бюджеты рекламы"),
    (("nq_stats", "nq_get_minus", "nq_set_minus"), "Поисковые кластеры"),
    (("statistics", "st_orders", "st_sales"), "Заказы и выкупы"),
    (("fin_detailed",), "Финансовый отчёт"),
    (("analytics", "st_stocks", "funnel", "funnel_hist", "item_rating", "search_items"), "Аналитика: воронка и остатки"),
    (("news", "notices", "tariff_box", "tariff_comm"), "Новости и тарифы WB"),
    (("measure_wh", "measure_pen"), "Замеры склада"),
    (("cards",), "Карточки товаров"),
    (("drafts",), "Поставки"),
]
PATHS = [("/adv", "Реклама"), ("/api/advert", "Реклама"), ("statistics-api", "Заказы и выкупы"),
         ("finance-api", "Финансовый отчёт"), ("seller-analytics-api", "Аналитика"), ("common-api", "Новости и тарифы WB"),
         ("content-api", "Карточки товаров"), ("feedbacks", "Отзывы и вопросы"), ("supplies-api", "Поставки")]


def section(group: str) -> str:
    for names, title in SECTIONS:
        if group in names:
            return title
    return "Данные WB"


def _until(ts: float) -> str:
    d = datetime.fromtimestamp(ts, MSK)
    today = datetime.now(MSK).date()
    day = "" if d.date() == today else "завтра " if d.date() == today + timedelta(days=1) else d.strftime("%d.%m ")
    return f"{day}{d:%H:%M} МСК"


def _dur(sec: float) -> str:
    m = int(sec // 60) + 1
    return f"{m} мин" if m < 60 else f"{m // 60} ч {m % 60} мин" if m % 60 else f"{m // 60} ч"


def limits(token: str, now: float = None) -> list[dict]:
    """Действующие ограничения WB по токену: запреты (429) и наши окна, где ждём дольше 15 минут."""
    now = now or time.time()
    tail, out, seen = token[-16:], [], set()
    for store, kind in ((wb_client._penalty, "block"), (wb_client._planned, "plan")):
        for (t, group), until in store.items():
            left = until - now
            if t != tail or left <= (0 if kind == "block" else 15 * 60):
                continue
            sec = section(group)
            if (sec, kind) in seen:
                continue
            seen.add((sec, kind))
            if kind == "block":
                text = (f"WB временно ограничил запросы, раздел «{sec}». Это обычная защита WB от частых запросов: "
                        f"данные пока показываются по последнему обновлению, сервис сам продолжит около {_until(until)} "
                        f"(через {_dur(left)}).")
            else:
                text = (f"«{sec}»: WB разрешает обновлять эти данные редко. Следующее обновление — около {_until(until)}, "
                        f"до этого показываем последние данные.")
            out.append({"level": "info" if kind == "plan" else "warn", "section": sec, "text": text, "until": until})
    return sorted(out, key=lambda x: x["until"])


def _ozon(e: str) -> dict:
    sec = e.split(":", 1)[0] if ":" in e[:30] else "Данные Ozon"
    if "ограничил" in e or "Ozon 429" in e:
        level, text = "warn", "Ozon временно ограничил запросы. Показываем последние данные, загрузка продолжится сама."
    elif "Ozon 401" in e or "Ozon 403" in e:
        level, text = "error", "Ozon отказал ключу в этих данных: ключ отозван, истёк или у него нет прав на чтение отправлений и товаров. Замените ключ в Настройках."
    elif "не ответил" in e or re.search(r"Ozon 5\d\d", e):
        level, text = "info", "Ozon не ответил. Повторим автоматически в следующем цикле."
    elif "валют" in e:
        level, text = "warn", "Заказы не загружены: валюта не указана или их несколько, складывать такие суммы нельзя. Прежние данные на месте."
    else:
        level, text = "warn", "Не удалось разобрать ответ Ozon, прежние данные на месте. Повторим автоматически; если повторяется — напишите нам."
    return {"level": level, "section": sec, "text": text, "detail": e}


def from_error(err: str, platform: str = "wb") -> dict:
    """Текст last_error -> понятное уведомление."""
    e = err or ""
    if platform == "ozon":
        return _ozon(e)
    head = e.split(":", 1)[0] if ":" in e[:30] else ""
    sec = head or next((t for k, t in PATHS if k in e), "Данные WB")
    if "ограничил" in e or "лимит" in e.lower():
        return {"level": "warn", "section": sec, "text": f"WB временно ограничил запросы, раздел «{sec}». Сервис подождёт и продолжит сам.", "detail": e}
    if re.search(r"-> 401|unauthori|токен", e, re.I):
        return {"level": "error", "section": sec, "text": "WB не принимает токен: возможно, он истёк или его отозвали. Замените токен в Настройках.", "detail": e}
    if "-> 403" in e:
        return {"level": "warn", "section": sec, "text": f"У токена нет доступа к разделу «{sec}». Если он нужен — выпустите токен с этой категорией.", "detail": e}
    if "сбой сети" in e or "timeout" in e.lower():
        return {"level": "info", "section": sec, "text": "Не удалось связаться с WB. Повторим автоматически в следующем цикле.", "detail": e}
    if re.search(r"-> 5\d\d", e):
        return {"level": "info", "section": sec, "text": f"У WB временный сбой (раздел «{sec}»). Повторим автоматически.", "detail": e}
    return {"level": "warn", "section": sec, "text": f"Не удалось обновить раздел «{sec}». Повторим автоматически; если повторяется — напишите нам.", "detail": e}
