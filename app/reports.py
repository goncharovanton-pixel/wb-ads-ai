"""Ежедневный отчёт и копия базы в Telegram, сводка /status, сторож циклов (что давно не работало)."""
import logging
import time
from datetime import timedelta

from sqlalchemy import func, select

from . import backup, coverage, notices, notify
from .db import Session
from .models import AdDay, AppSetting, DataDay, Review, SaleDay, Seller, served

log = logging.getLogger("wbads.reports")
REPORT_HOUR = 10  # МСК
# имя цикла -> время последнего успешного прохода (time.time()); заполняет main._loop
HEARTBEAT: dict[str, float] = {}
STARTED = time.time()


def _num(v: float) -> str:
    return f"{v:,.0f}".replace(",", " ")


async def seller_day(session, seller: Seller, day: str) -> str:
    q, s = (await session.execute(select(func.sum(SaleDay.orders_qty), func.sum(SaleDay.orders_sum)).where(
        SaleDay.seller_id == seller.id, SaleDay.day == day))).one()
    spend, ad_orders = (await session.execute(select(func.sum(AdDay.spend), func.sum(AdDay.orders)).where(
        AdDay.seller_id == seller.id, AdDay.day == day))).one()
    sent = (await session.execute(select(func.count()).where(
        Review.seller_id == seller.id, Review.status == "sent",
        func.date(Review.sent_at) == day))).scalar()
    waiting = (await session.execute(select(func.count()).where(
        Review.seller_id == seller.id, Review.status.in_(("draft", "new", "error"))))).scalar()
    drr = (spend or 0) / s * 100 if s else None
    if seller.platform == "ozon":  # загружаются только заказы: нули рекламы и отзывов были бы неправдой
        row = await session.scalar(select(DataDay).where(DataDay.seller_id == seller.id, DataDay.source == "sales", DataDay.day == day))
        cur = "₽" if seller.currency in (None, "RUB") else seller.currency
        lines = [f"📦 {seller.name} (Ozon)", f"Заказы: {q or 0} шт. на {_num(s or 0)} {cur}" if row else "Заказы: данные за этот день не загружены",
                 "Реклама Ozon в сервис не загружается"]
        if seller.last_error:
            lines.append(f"⚠️ {notices.from_error(seller.last_error, 'ozon')['text']}")
        return "\n".join(lines)
    async def loaded(source: str) -> str | None:
        """None — за этот день ничего не загружено (это не ноль); иначе пометка о неполноте."""
        full, gaps = await coverage.known_days(session, seller.id, source, day, day)
        if day in full:
            return ""
        return None if gaps.get(day) == "не загружено" else " (данные неполные)"
    sales, ads = await loaded("sales"), await loaded("ads")
    missing = "данные за этот день не загружены"
    lines = [f"📦 {seller.name}",
             f"Заказы: {q or 0} шт. на {_num(s or 0)} ₽{sales}" if sales is not None else f"Заказы: {missing}",
             f"Реклама: {_num(spend or 0)} ₽, заказов с рекламы {ad_orders or 0}{ads}"
             + (f", ДРР {drr:.1f} %" if drr is not None and sales == "" and ads == "" else "") if ads is not None else f"Реклама: {missing}",
             f"Ответов на отзывы отправлено: {sent}; ждут вас: {waiting}"]
    if seller.halted:
        lines.append("⛔ Стоп-кран включён: сервис ничего не отправляет в WB")
    if seller.last_error:
        lines.append(f"⚠️ {seller.last_error[:300]}")
    return "\n".join(lines)


async def status_text(session, account_id: int = 1) -> str:
    from .runner import msk_now
    today = msk_now().date().isoformat()
    parts = [f"Сводка за сегодня, {today}"]
    for s in (await session.scalars(select(Seller).where(Seller.account_id == account_id, served()).order_by(Seller.id))).all():
        parts.append(await seller_day(session, s, today))
    return "\n\n".join(parts)


async def daily():
    """Раз в сутки после REPORT_HOUR МСК: отчёт за вчера и копия базы во все привязанные чаты."""
    from .runner import msk_now
    t = msk_now()
    if t.hour < REPORT_HOUR:
        return
    today = t.date().isoformat()
    async with Session() as session:
        row = await session.get(AppSetting, "report_day")
        if row and row.value == today:
            return
        if not await notify.bot_token(session):
            return
        if row is None:
            session.add(AppSetting(key="report_day", value=today))
        else:
            row.value = today
        await session.commit()
        day = (t.date() - timedelta(days=1)).isoformat()
        by_acc: dict[int, list[str]] = {}
        for s in (await session.scalars(select(Seller).where(served()).order_by(Seller.id))).all():
            by_acc.setdefault(s.account_id or 1, []).append(await seller_day(session, s, day))
    for acc, parts in by_acc.items():
        await notify.send("\n\n".join([f"📊 Отчёт за {day}"] + parts), dedup=False, account_id=acc)
    path = backup.run()
    if path:  # копия всей базы — только владельцу платформы
        await notify.send_file(str(path), f"Копия базы WB Ads AI за {today}. Без SECRET_KEY из .env токены WB в ней не расшифровать — храните ключ отдельно.", account_id=1)


def stale(periods: dict[str, int]) -> list[str]:
    """Циклы, которые не проходили дольше трёх своих периодов (минуты)."""
    t = time.time()
    out = []
    for name, minutes in periods.items():
        last = HEARTBEAT.get(name, STARTED)
        if t - last > 3 * minutes * 60 + 300:
            out.append(f"{name}: {int((t - last) // 60)} мин без успешного прохода")
    return out
