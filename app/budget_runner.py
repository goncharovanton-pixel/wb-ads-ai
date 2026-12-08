"""Автопополнение бюджетов: идёт в быстром цикле ставок (раз в BID_CYCLE_MINUTES) под runner.LOCK."""
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select

from . import budget
from .config import settings
from .crypto import decrypt
from .models import BudgetRule, BudgetTopup, Item, Seller
from .runner import MSK, msk_now
from .wb_client import WBClient, WBError

log = logging.getLogger("wbads.budget")


def _day_start():
    """Начало суток МСК в UTC: SQLite хранит время без пояса, а записи пишутся в UTC."""
    t = msk_now()
    return datetime(t.year, t.month, t.day, tzinfo=MSK).astimezone(timezone.utc)


async def topped_today(session, seller_id: int, advert_id: int) -> float:
    """Пополнено за сутки МСК: сделанные и пробные (чтобы DRY_RUN вёл себя как настоящий режим)."""
    v = await session.scalar(select(func.sum(BudgetTopup.amount)).where(
        BudgetTopup.seller_id == seller_id, BudgetTopup.advert_id == advert_id,
        BudgetTopup.status.in_(("done", "dry_run")), BudgetTopup.created_at >= _day_start()))
    return float(v or 0)


async def failed_recently(session, seller_id: int, advert_id: int, minutes: int = 60) -> bool:
    """После ошибки WB не повторяем пополнение каждые 10 минут: пауза на час."""
    since = datetime.now(timezone.utc) - timedelta(minutes=minutes)
    return bool(await session.scalar(select(func.count(BudgetTopup.id)).where(
        BudgetTopup.seller_id == seller_id, BudgetTopup.advert_id == advert_id,
        BudgetTopup.status == "failed", BudgetTopup.created_at >= since)))


async def campaign_status(session, seller_id: int) -> dict[int, int]:
    rows = (await session.execute(select(Item.advert_id, Item.status).where(Item.seller_id == seller_id))).all()
    return {int(a): s for a, s in rows if s is not None}


async def topup_seller(session, seller: Seller) -> int:
    """Пополняет бюджеты кампаний с включённым правилом. Возвращает число пополнений (и пробных)."""
    rules = (await session.scalars(select(BudgetRule).where(
        BudgetRule.seller_id == seller.id, BudgetRule.enabled.is_(True)))).all()
    if not rules:
        return 0
    status = await campaign_status(session, seller.id)
    rules = [r for r in rules if status.get(int(r.advert_id)) in budget.TOPUP_STATUSES]
    if not rules:
        return 0
    client = WBClient(decrypt(seller.token_enc), seller.id)
    budgets = await client.budgets([int(r.advert_id) for r in rules])
    balance = await client.balance()
    done = 0
    for r in rules:
        rule = {c.name: getattr(r, c.name) for c in r.__table__.columns}
        before = budgets.get(int(r.advert_id))
        money = budget.available(balance, r.source)
        amount, reason = budget.plan_topup(rule, before, await topped_today(session, seller.id, r.advert_id), money)
        if not amount or await failed_recently(session, seller.id, r.advert_id):
            continue
        row = BudgetTopup(seller_id=seller.id, advert_id=r.advert_id, amount=amount, source=r.source,
                          budget_before=before, reason=reason)
        if settings.dry_run:
            row.status, row.budget_after = "dry_run", (before or 0) + amount
        else:
            try:
                row.budget_after = await client.deposit(int(r.advert_id), amount, r.source)
                row.status = "done"
                field = budget.SOURCES[r.source][1]
                balance[field] = (balance.get(field) or 0) - amount  # чтобы следующая кампания видела остаток
                if r.start_after and status.get(int(r.advert_id)) == 11:
                    try:
                        await client.start(int(r.advert_id))
                        row.reason += "; кампания запущена с паузы"
                    except WBError as e:
                        row.reason += f"; запустить не удалось: {e}"
            except WBError as e:
                row.status, row.error = "failed", str(e)[:500]
                log.warning("пополнение кампании %s: %s", r.advert_id, e)
        session.add(row)
        done += 1
    await session.commit()
    return done
