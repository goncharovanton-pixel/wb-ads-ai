"""Проверка связи с кабинетом WB. Ничего не меняет, только читает.

Запуск:  python -m app.check      (токен спросит в терминале, на экран он не выводится)
Печатает, какие методы ответили и какие поля пришли, без самих данных и без токена.
"""
import asyncio
import getpass
import os
from datetime import date, timedelta

from . import finance, parsing
from .wb_client import WBClient


def shape(obj, depth=0):
    """Структура ответа: только имена полей и типы."""
    if depth > 4:
        return "..."
    if isinstance(obj, dict):
        return {k: shape(v, depth + 1) for k, v in list(obj.items())[:30]}
    if isinstance(obj, list):
        return [shape(obj[0], depth + 1)] if obj else []
    return type(obj).__name__


async def main():
    token = os.getenv("WB_TOKEN") or getpass.getpass(
        "Токен WB (категории «Продвижение», «Статистика», «Финансы», «Аналитика»; только чтение): ")
    client = WBClient(token.strip(), seller_id=0)
    ok = True

    async def step(title, coro):
        nonlocal ok
        try:
            result = await coro
            print(f"[OK]     {title}")
            return result
        except Exception as e:
            ok = False
            print(f"[ОШИБКА] {title}\n         {e}")
            return None

    count = await step("Список кампаний", client.campaigns_count())
    ids = parsing.campaign_ids(count or {})
    if count is not None:
        by_status = {g.get("status"): g.get("count") for g in count.get("adverts") or []}
        print(f"         по статусам: {by_status}; активных и на паузе: {len(ids)}")
    if not ids:
        print("Кампаний в статусах 9 (активна) и 11 (пауза) нет — дальше проверять нечего.")
        return

    adverts = await step("Настройки кампаний и ставки", client.adverts(ids[:50]))
    rows = parsing.adverts(adverts or [])
    if adverts:
        print(f"         поля: {shape(adverts[0])}")
        print(f"         разобрано строк «кампания × товар × зона»: {len(rows)}")
        if not rows:
            ok = False
            print("         [ВНИМАНИЕ] ответ пришёл, но формат не тот, что ждёт parsing.adverts")

    end = date.today()
    begin = end - timedelta(days=6)
    stats = await step("Статистика за 7 дней (ждёт до 20 секунд)",
                       client.fullstats(ids[:5], begin.isoformat(), end.isoformat()))
    if stats:
        print(f"         поля: {shape(stats[0])}")
        print(f"         разобрано пар «кампания × товар»: {len(parsing.fullstats(stats))}")

    if rows:
        first = rows[0]
        nm_ids = sorted({r["nm_id"] for r in rows if r["advert_id"] == first["advert_id"]})[:20]
        mins = await step("Минимальные ставки",
                          client.min_bids(first["advert_id"], nm_ids, first["payment_type"]))
        if mins is not None:
            print(f"         поля: {shape(mins)}")
            print(f"         разобрано ставок: {len(parsing.min_bids(mins))}")

    search = [r for r in rows if r["bid_type"] == "manual" and r["placement"] == "search"]
    if search:
        pair = {"advert_id": search[0]["advert_id"], "nm_id": search[0]["nm_id"]}
        nq = await step("Статистика поисковых кластеров",
                        client.normquery_stats([pair], begin.isoformat(), end.isoformat()))
        if nq:
            print(f"         поля: {shape(nq[0])}")
            print(f"         разобрано кластеров: {len(parsing.cluster_stats(nq))}")
        minus = await step("Минус-фразы кампании", client.get_minus(pair["advert_id"], pair["nm_id"]))
        if minus is not None:
            print(f"         поля: {shape(minus)}")
            parsed = parsing.minus_phrases(minus, pair["advert_id"], pair["nm_id"])
            print("         минус-фраз: " + ("формат не распознан" if parsed is None else str(len(parsed))))
    else:
        print("Кампаний с ручной ставкой в поиске нет — кластеры не проверялись.")

    print("\nПродажи (нужна категория «Статистика» в этом же токене):")
    since = (end - timedelta(days=3)).isoformat()
    for title, call in (("Заказы за 3 дня", client.stat_orders(since)),
                        ("Выкупы и возвраты за 3 дня", client.stat_sales(since))):
        data = await step(title, call)
        if data is not None:
            print(f"         строк: {len(data)}; поля: {sorted(shape(data)[0]) if data else '—'}")

    print("\nОстатки на складах WB (нужна категория «Аналитика»):")
    data = await step("Остатки", client.stat_stocks(max_pages=1))
    if data is not None:
        print(f"         строк: {len(data)}; поля: {sorted(shape(data)[0]) if data else '—'}")
        print(f"         разобрано товаров: {len(parsing.stocks(data))}")
        if data and not parsing.stocks(data):
            ok = False
            print("         [ВНИМАНИЕ] ответ пришёл, но формат не тот, что ждёт parsing.stocks")

    print("\nФинансовый отчёт (нужна категория «Финансы»; отчёт WB формирует раз в неделю):")
    fin = await step("Детальный отчёт о реализации за 14 дней",
                     client.finance_report((end - timedelta(days=14)).isoformat(), end.isoformat(), max_pages=1))
    if fin is not None:
        print(f"         строк: {len(fin)}; поля: {sorted(fin[0]) if fin else '—'}")
        days = finance.report_days(fin)
        print("         разобрано, ₽: " + ", ".join(
            f"{k} {sum(d[k] for d in days):.0f}" for k in ("retail", "for_pay", *finance.EXPENSE_FIELDS, *finance.INFO_FIELDS)))
        kinds = {}
        for t in finance.deduction_types(fin):
            kinds[(t["name"], t["kind"])] = kinds.get((t["name"], t["kind"]), 0) + t["amount"]
        for (name, kind), amount in sorted(kinds.items(), key=lambda kv: -abs(kv[1])):
            print(f"         удержание «{name}»: {amount:.0f} ₽ -> {kind}")

    print("\nБюджеты рекламы (только чтение, ничего не пополняется):")
    bal = await step("Счёт, баланс и бонусы", client.balance())
    if bal is not None:
        print(f"         поля: {shape(bal)}")
    if ids:
        b = await step("Остатки бюджетов кампаний", client.budgets(ids[:50]))
        if b is not None:
            print(f"         кампаний с бюджетом: {len(b)}; пример: {list(b.items())[:3]}")

    print("\nИзменения WB (новости и тарифы — любой токен; уведомления — персональный или сервисный токен):")
    from datetime import datetime, timezone
    from . import wb_news
    news = await step("Новости портала продавцов за 7 дней", client.news(date_from=(end - timedelta(days=7)).isoformat()))
    if news is not None:
        print(f"         новостей: {len(news)}; поля: {sorted(news[0]) if news else '—'}")
    notes = await step("Уведомления кабинета", client.notifications(10))
    if notes is not None:
        print(f"         уведомлений: {len(notes)}; поля: {sorted(notes[0]) if notes else '—'}")
        for n in notes[:5]:
            print(f"         · {n.get('title')}")
    box = await step("Тарифы для коробов на сегодня", client.tariffs_box(end.isoformat()))
    if box is not None:
        rows = wb_news.tariff_rows(box)
        print(f"         складов: {len(rows)}; следующие тарифы с: {box.get('dtNextBox') or '—'}; пример: {rows[:1]}")
    comm = await step("Комиссии по категориям", client.commissions())
    if comm is not None:
        print(f"         категорий: {len(comm)}; поля: {sorted(comm[0]) if comm else '—'}")
    now = datetime.now(timezone.utc)
    a, b = (now - timedelta(days=90)).strftime("%Y-%m-%dT%H:%M:%SZ"), now.strftime("%Y-%m-%dT%H:%M:%SZ")
    for title, call in (("Замеры склада за 90 дней", client.warehouse_measurements(a, b)),
                        ("Штрафы за занижение габаритов за 90 дней", client.measurement_penalties(a, b))):
        data = await step(title, call)
        if data is not None:
            print(f"         записей: {len(data)}; поля: {sorted(data[0]) if data else '—'}")

    print("\nФакторы продаж: оценки товаров (категория «Аналитика») и позиции в поиске (нужна подписка «Джем»):")
    y = (datetime.now(timezone.utc) - timedelta(days=1)).date()
    items = await step("Оценки товаров за год (item-rating)", client.item_rating((y - timedelta(days=363)).isoformat(), y.isoformat()))
    if items is not None:
        rated = parsing.item_rating(items)
        print(f"         товаров: {len(items)}; поля: {sorted(items[0]) if items else '—'}")
        print(f"         разобрано: {len(rated)}; пример: {list(rated.items())[:1]}; скрыты из каталога: "
              f"{[nm for nm, r in rated.items() if r['shadowed']] or 'нет'}")
    nm_sample = sorted(parsing.item_rating(items or []))[:20]
    if nm_sample:
        found = await step("Позиции в поиске за вчера (search-report, без «Джема» — ошибка, это нормально)",
                           client.search_items(nm_sample, y.isoformat(), y.isoformat()))
        if found is not None:
            print(f"         товаров: {len(found)}; поля: {sorted(found[0]) if found else '—'}; "
                  f"пример: {list(parsing.search_items(found).items())[:1]}")

    print("\nИтог:", "всё читается, можно подключать кабинет в панели." if ok
          else "есть расхождения — пришлите этот вывод, поправлю клиент.")


if __name__ == "__main__":
    asyncio.run(main())
