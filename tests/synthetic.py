"""Вымышленные магазины для тестов и снимков. Числа из макетов живут только здесь.

WB 615 000 ₽ и Ozon 369 000 ₽ за 14 закрытых суток; реклама WB 49 200 ₽, из них 3 600 ₽ — кампания без заказов."""
import json
import os
import sys
from datetime import timedelta

WB_SUM, OZON_SUM, WB_ADS, IDLE_ADS = 615_000, 369_000, 49_200, 3_600
WAVE = [0.80, 0.86, 0.95, 1.02, 1.10, 1.22, 1.15, 0.90, 0.94, 1.00, 1.06, 1.12, 1.30, 1.18]
LONG = "Очень длинное название магазина подарков, свечей и упаковки для проверки переноса"


def split(total: int, n: int) -> list[int]:
    """total целыми рублями по n дням волной; сумма сходится точно."""
    w = [WAVE[i % len(WAVE)] for i in range(n)]
    out = [int(total * x / sum(w)) for x in w]
    out[-1] += total - sum(out)
    return out


def block_network():
    """Любой выход наружу в тесте — ошибка."""
    from app import llm, ozon_client, wb_client

    async def no(*a, **k):
        raise wb_client.WBError("синтетический стенд: сети нет")

    async def oz(*a, **k):
        raise ozon_client.OzonNetworkError("синтетический стенд: сети нет")

    async def scopes(tok):
        return {k: None for k in wb_client.SCOPES}

    async def none(*a, **k):
        return None
    wb_client.WBClient._call = no
    wb_client.check_scopes, wb_client.seller_info = scopes, none
    ozon_client.SellerAPI.call, ozon_client.PerfAPI.call = oz, oz
    for name in ("ask", "chat", "complete"):
        if hasattr(llm, name):
            setattr(llm, name, no)


async def seed(big: bool = False):
    from app import coverage, db, runner
    from app.auth import hash_password
    from app.crypto import encrypt
    from app.models import (Account, ActionLog, AdCampaignDay, AdDay, Base, BidChange, CostPrice, Decision, FinanceDay, FunnelDay, Item, Product,
                            SaleDay, Seller, SourceState, Stock, User, now)
    end = runner.msk_now().date() - timedelta(days=1)
    today = (end + timedelta(days=1)).isoformat()
    day = lambda n: (end - timedelta(days=n)).isoformat()  # noqa: E731  0 — вчера
    all_days = [day(n) for n in range(180)]
    async with db.engine.begin() as c:
        await c.run_sync(Base.metadata.create_all)
    async with db.Session() as s:
        s.add_all([Account(id=1, name="Синтетика", kind="platform", max_cabinets=100), Account(id=2, name="Второй клиент", kind="tester"),
                   Account(id=3, name="Пустой клиент", kind="tester")])
        for login, role, acc in (("owner", "owner", 1), ("manager", "manager", 1), ("second", "owner", 2), ("empty", "owner", 3)):
            s.add(User(login=login, name="", role=role, account_id=acc, password_hash=hash_password(login + "-pass-1")))
        ok = {k: True for k in ("promotion", "statistics", "analytics", "finance", "content", "supplies", "prices", "feedbacks", "chat")}
        kw = dict(checked_at=now(), currency="RUB", created_at=now() - timedelta(days=200))
        wb = Seller(id=1, account_id=1, name="Свечи и дом", token_enc=encrypt("w" * 40), scopes=json.dumps(ok), last_sync=now(), **kw)
        oz = Seller(id=2, account_id=1, name="Свечи и дом", platform="ozon", ext_id="1000001", token_enc=encrypt("o" * 40),
                    scopes=json.dumps({"seller": True, "performance": "none"}), last_sync=now(), **kw)
        other = Seller(id=3, account_id=2, name="Свечи и дом", token_enc=encrypt("x" * 40), scopes=json.dumps(ok), last_sync=now(), **kw)
        s.add_all([wb, oz, other])
        await s.flush()

        def sales(sid, nms, total, mult=1):
            for block in range(13):  # 13 блоков по 14 дней — 182 дня; прошлые блоки на 8 % меньше
                part = split(int(total * mult * (1 if block == 0 else 0.92)), 14)
                for i, v in enumerate(part):
                    n = block * 14 + 13 - i
                    if n > 179:
                        continue
                    rest = v
                    for k, (nm, art, price, w) in enumerate(nms):
                        share = rest if k == len(nms) - 1 else int(v * w)
                        rest -= share
                        q = max(1, round(share / price))
                        s.add(SaleDay(seller_id=sid, nm_id=nm, day=day(n), article=art, orders_qty=q, orders_sum=share, sales_qty=int(q * 0.8),
                                      sales_sum=round(share * 0.56), returns_qty=0, cancels=0, buyer_sum=round(share * 0.82), fbs_qty=0, subject="Свечи"))
        k = 40 if big else 1
        wb_nms = [(101, "СВЕЧА-АМБРА", 890, .45), (102, "СВЕЧА-ХЛОПОК", 760, .3), (103, "НАБОР-ПОДАРОЧНЫЙ-ДЛИННЫЙ-АРТИКУЛ", 1990, .2), (104, "ФИТИЛЬ", 290, .05)]
        oz_nms = [(201, "OZ-АМБРА", 920, .6), (202, "OZ-НАБОР", 2100, .4)]
        sales(1, wb_nms, WB_SUM, k)
        sales(2, oz_nms, OZON_SUM, k)
        sales(3, [(901, "ЧУЖОЙ-ТОВАР", 500, 1)], 7_777_000)
        for sid in (1, 2, 3):
            await coverage.mark_days(s, sid, "sales", all_days, today)
            for src in ("sales", "stock") + (("ads", "finance") if sid != 2 else ()):
                s.add(SourceState(seller_id=sid, source=src, ok_at=now()))
        await coverage.mark_days(s, 1, "ads", all_days, today)
        await coverage.mark_days(s, 3, "ads", all_days, today)

        def ad(advert, nm, n, spend, views, clicks, carts, orders):
            s.add(AdCampaignDay(seller_id=1, advert_id=advert, nm_id=nm, day=day(n), spend=spend, views=views, clicks=clicks, atbs=carts, orders=orders, order_sum=orders * 800))
            s.add(AdDay(seller_id=1, nm_id=nm, day=day(n), spend=spend, views=views, clicks=clicks, atbs=carts, orders=orders, order_sum=orders * 800))
        for block in range(13):
            main_, idle = split((WB_ADS - IDLE_ADS) * k, 14), split(IDLE_ADS * k, 14)
            for i in range(14):
                n = block * 14 + 13 - i
                if n > 179:
                    continue
                ad(502, 101, n, main_[i], 9000, 270 if block == 0 else 450, 60, 25)  # CTR 3 % против 5 % раньше
                ad(501, 104, n, idle[i], 420, 14, 1 if block == 0 else 3, 0 if block == 0 else 1)
        for advert, nm, name, bid in ((501, 104, "Фитили — поиск", 260), (502, 101, "Амбра — единая ставка", 410)):
            s.add(Item(seller_id=1, advert_id=advert, name=name, status=9, bid_type="unified", nm_id=nm, placement="combined", bid=bid, min_bid=150, bid_at=now(),
                       views=1000, clicks=40, orders=0 if advert == 501 else 9, spend=1800, revenue=0 if advert == 501 else 9000, spend_today=120, spend_day=today, spend_at=now()))
        for sid, nms in ((1, wb_nms), (2, oz_nms)):
            for j, (nm, art, price, _) in enumerate(nms):
                q = [18, 900, 160, 700][j] * k if sid == 1 else [600, 220][j] * k
                s.add(Stock(seller_id=sid, nm_id=nm, article=art, subject="Свечи", quantity=q, wb_quantity=q // 2, mp_quantity=q - q // 2, balance_sum=q * price))
                s.add(Product(seller_id=sid, nm_id=nm, vendor_code=art, title="Товар для синтетической проверки", cost_price=round(price * .4),
                              margin=round(price * .22), margin_gross=round(price * .62), buyout_pct=80, ai_enabled=False))
                s.add(CostPrice(seller_id=sid, nm_id=nm, valid_from="2026-01-01", cost=round(price * .4)))
                for n in range(60):
                    if sid == 1:
                        s.add(FunnelDay(seller_id=1, nm_id=nm, day=day(n), open_count=900, cart_count=90, order_count=30))
        for n in range(3, 90):
            for nm, art, price, _ in wb_nms:
                s.add(FinanceDay(seller_id=1, nm_id=nm, day=day(n), article=art, sales_qty=8, returns_qty=0, retail=price * 8, for_pay=price * 5.4, logistics=300, base=price * 9))
        s.add_all([BidChange(seller_id=1, advert_id=502, nm_id=101, placement="combined", old_bid=390, new_bid=410, source="user", reason="Ставка ниже расчётной", user="owner"),
                   Decision(seller_id=1, advert_id=501, nm_id=104, placement="combined", payment_type="cpm", old_bid=260, new_bid=200, reason="Нет заказов", status="failed",
                            error="Отказ финальной проверки: ставка в кабинете уже другая"),
                   ActionLog(account_id=1, seller_id=1, user="owner", action="Настройки кабинета", details="daily_cap: None → 5000"),
                   ActionLog(account_id=2, seller_id=3, user="second", action="ЧУЖОЕ ДЕЙСТВИЕ", details="секрет второго клиента")])
        await s.commit()


async def edit(fn):
    """Точечно изменить базу стенда: fn(session) — корутина."""
    from app import db
    async with db.Session() as s:
        r = await fn(s)
        await s.commit()
        return r


async def as_loaded(s):
    """Магазин Ozon в том виде, в каком его оставляет загрузка: заказы и остатки есть, выкупов и цен остатков нет."""
    from sqlalchemy import update

    from app.models import SaleDay, Stock
    await s.execute(update(SaleDay).where(SaleDay.seller_id == 2).values(sales_qty=0, sales_sum=0, returns_qty=0, buyer_sum=0, subject=None))
    await s.execute(update(Stock).where(Stock.seller_id == 2).values(balance_sum=None, subject=None))


def serve(port: int):
    """Стенд для браузерных проверок: база во временной папке, фоновые циклы не запускаются, сеть закрыта."""
    import asyncio

    import uvicorn
    block_network()
    asyncio.run(seed(big="big" in sys.argv))
    if "ozon" in sys.argv:
        asyncio.run(edit(as_loaded))
    from app import db
    asyncio.run(db.engine.dispose())
    import app.main as m
    uvicorn.run(m.app, host="127.0.0.1", port=port, lifespan="off", log_level="warning")


if __name__ == "__main__":
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    serve(int(sys.argv[1]))
