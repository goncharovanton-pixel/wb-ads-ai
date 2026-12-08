"""Проверка черновиков поставок на живом кабинете: создать черновик на 1 штуку, прочитать и удалить.

Запуск (на сервере, где работает сервис):
  docker compose exec app python -m app.supply_test            токен магазина из базы, черновик удаляется
  docker compose exec app python -m app.supply_test --keep     черновик остаётся: посмотреть в кабинете WB
  docker compose exec app python -m app.supply_test --nm 12345 конкретный товар (артикул WB)
Без Docker: python -m app.supply_test. Токен — из базы (первый магазин или --seller N) или из WB_TOKEN.

Черновик — не поставка: он не бронирует склад и ничего не стоит, его видно в кабинете в «Поставки» → «Черновики».
"""
import argparse
import asyncio
import os

from sqlalchemy import select

from .crypto import decrypt
from .db import Session
from .models import Seller
from .wb_client import WBClient, WBError


async def main(args):
    token, seller_id = os.getenv("WB_TOKEN"), 0
    if not token:
        async with Session() as s:
            q = select(Seller).order_by(Seller.id)
            if args.seller:
                q = q.where(Seller.id == args.seller)
            seller = await s.scalar(q.limit(1))
        if seller is None:
            print("В базе нет магазина: подключите кабинет в панели или задайте WB_TOKEN")
            return
        token, seller_id = decrypt(seller.token_enc), seller.id
        print(f"Магазин: {seller.name} (id {seller.id})")
    client = WBClient(token.strip(), seller_id)

    print("1. Штрихкоды из карточек (API «Контент»)…")
    cards = await client.cards_dimensions(max_pages=5 if not args.nm else 50)
    pick = next(((nm, c) for nm, c in cards.items() if c.get("skus") and (not args.nm or nm == args.nm)), None)
    if pick is None:
        print("   Нет карточки со штрихкодом" + (f" для арт. {args.nm}" if args.nm else ""))
        return
    nm, card = pick
    sku = card["skus"][0]
    print(f"   товар {nm} ({card.get('subject')}), штрихкод {sku['sku']}, размер «{sku['size']}»")

    print("2. Черновики в кабинете сейчас…")
    before = await client.drafts()
    print(f"   всего черновиков: {before.get('total')}")

    print("3. Создаю черновик…")
    draft_id = await client.draft_create()
    print(f"   черновик {draft_id}")
    try:
        print("4. Добавляю 1 шт…")
        bad = await client.draft_add(draft_id, [{"sku": sku["sku"], "quantity": 1}])
        if bad:
            print(f"   WB отклонил: {bad}")
        items = await client.draft_items(draft_id)
        print(f"   в черновике: позиций {items.get('skuQuantity')}, штук {items.get('itemQuantity')}; "
              f"{[(i.get('vendorCode'), i.get('quantity')) for i in items.get('items') or []]}")
    finally:
        if args.keep:
            print("Черновик оставлен: «Поставки» → «Черновики» в кабинете WB. Удалите его там, когда посмотрите.")
        else:
            await client.draft_delete(draft_id)
            print("5. Черновик удалён (откат).")
    print("Готово: черновики поставок работают.")


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--keep", action="store_true", help="не удалять черновик")
    p.add_argument("--nm", type=int, help="артикул WB товара")
    p.add_argument("--seller", type=int, help="id магазина в базе")
    try:
        asyncio.run(main(p.parse_args()))
    except WBError as e:
        print(f"Ошибка WB: {e}\nЕсли 401/403 — в токене нет категории «Поставки» или токен базовый (нужен персональный или сервисный).")
