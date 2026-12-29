"""Автопополнение бюджетов: идёт в быстром цикле ставок (раз в BID_CYCLE_MINUTES) под runner.LOCK."""
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select

from . import budget
from .config import settings
from .crypto import decrypt
from .models import BudgetRule, BudgetTopup, Item, Seller
from .runner import MSK, msk_now
from .wb_client import WBClient, WBError, WBNetworkError

log = logging.getLogger("wbads.budget")
COUNTED = ("done", "dry_run", "pending", "unknown")


def _day_start():
    """Начало суток МСК в UTC: SQLite хранит время без пояса, а записи пишутся в UTC."""
    t = msk_now()
    return datetime(t.year, t.month, t.day, tzinfo=MSK).astimezone(timezone.utc)


async def topped_today(session, seller_id: int, advert_id: int) -> float:
    """Пополнено за сутки МСК: сделанные, пробные (чтобы DRY_RUN вёл себя как настоящий режим), а также
    начатые и с неизвестным исходом — WB мог их принять, поэтому считаем их потраченными."""
    v = await session.scalar(select(func.sum(BudgetTopup.amount)).where(
        BudgetTopup.seller_id == seller_id, BudgetTopup.advert_id == advert_id,
        BudgetTopup.status.in_(COUNTED), BudgetTopup.created_at >= _day_start()))
    return float(v or 0)


async def failed_recently(session, seller_id: int, advert_id: int, minutes: int = 60) -> bool:
    """После ошибки WB не повторяем пополнение каждые 10 минут: пауза на час."""
    since = datetime.now(timezone.utc) - timedelta(minutes=minutes)
    return bool(await session.scalar(select(func.count(BudgetTopup.id)).where(
        BudgetTopup.seller_id == seller_id, BudgetTopup.advert_id == advert_id,
        BudgetTopup.status.in_(("failed", "unknown", "pending")), BudgetTopup.created_at >= since)))


async def unresolved_recently(session, seller_id: int, advert_id: int, hours: int = 24) -> bool:
    """Есть пополнение с неизвестным исходом (pending/unknown): WB мог его принять. Автоматически не повторяем,
    пока владелец не сверит бюджет в кабинете WB, — иначе возможно двойное списание после таймаута."""
    since = datetime.now(timezone.utc) - timedelta(hours=hours)
    return bool(await session.scalar(select(func.count(BudgetTopup.id)).where(
        BudgetTopup.seller_id == seller_id, BudgetTopup.advert_id == advert_id,
        BudgetTopup.status.in_(("unknown", "pending")), BudgetTopup.created_at >= since)))


async def campaign_status(session, seller_id: int) -> dict[int, int]:
    rows = (await session.execute(select(Item.advert_id, Item.status).where(Item.seller_id == seller_id))).all()
    return {int(a): s for a, s in rows if s is not None}


async def unconfirmed_adverts(session, seller_id: int) -> set[int]:
    """Кампании без подтверждённого расхода (не прислан, просрочен, прошлых суток): не пополняем
    и без заданных лимитов."""
    from . import dayspend
    from .runner import msk_now
    today = msk_now().date().isoformat()
    items = (await session.scalars(select(Item).where(Item.seller_id == seller_id))).all()
    return {int(i.advert_id) for i in items if i.stats_partial or dayspend.unconfirmed(i, today)}


async def over_limit_adverts(session, seller_id: int) -> set[int]:
    """Кампании, где есть товар с достигнутым (или неизвестным — не рискуем) дневным лимитом расхода."""
    from . import dayspend, engine as eng
    from .models import Product
    from .runner import msk_now
    limits = {p.nm_id: p.daily_budget for p in (await session.scalars(select(Product).where(
        Product.seller_id == seller_id, Product.daily_budget.isnot(None)))).all() if p.daily_budget}
    if not limits:
        return set()
    items = (await session.scalars(select(Item).where(Item.seller_id == seller_id))).all()
    ds = dayspend.day_spend(items, msk_now().date().isoformat())
    return {int(i.advert_id) for i in items if i.nm_id in limits
            and (eng.over_limit(ds.by_nm.get(i.nm_id, 0.0), limits[i.nm_id]) or i.nm_id in ds.doubt_nm)}


async def topup_seller(session, seller: Seller) -> int:
    """Пополняет бюджеты кампаний с включённым правилом. Возвращает число пополнений (и пробных)."""
    if not seller.autopilot or seller.halted:  # пополнения — часть управления рекламой: без него не тратим
        return 0
    rules = (await session.scalars(select(BudgetRule).where(
        BudgetRule.seller_id == seller.id, BudgetRule.enabled.is_(True)))).all()
    if not rules:
        return 0
    if seller.daily_cap:  # потолок расхода кабинета: достигнут или расход неизвестен — не пополняем
        from .runner import cabinet_spend
        spent = await cabinet_spend(session, seller.id)
        if spent is None or spent >= seller.daily_cap:
            log.info("пополнения кабинета %s пропущены: потолок %s, расход %s", seller.id, seller.daily_cap, spent)
            return 0
    status = await campaign_status(session, seller.id)
    rules = [r for r in rules if status.get(int(r.advert_id)) in budget.TOPUP_STATUSES]
    blocked = await over_limit_adverts(session, seller.id)  # жёсткий дневной лимит товара: не пополняем вопреки ему
    if blocked & {int(r.advert_id) for r in rules}:
        log.info("пополнения кампаний %s пропущены: дневной лимит товара", sorted(blocked))
    blocked |= await unconfirmed_adverts(session, seller.id)
    rules = [r for r in rules if int(r.advert_id) not in blocked]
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
        if amount and await unresolved_recently(session, seller.id, r.advert_id):
            log.info("пополнение кампании %s пропущено: прошлое пополнение с неизвестным исходом", r.advert_id)
            continue
        if not amount or await failed_recently(session, seller.id, r.advert_id):
            continue
        row = BudgetTopup(seller_id=seller.id, advert_id=r.advert_id, amount=amount, source=r.source,
                          budget_before=before, reason=reason)
        if settings.dry_run:
            row.status, row.budget_after = "dry_run", (before or 0) + amount
        else:
            # запись до запроса: если процесс упадёт или сеть оборвётся, пополнение всё равно учтётся в лимите
            row.status = "pending"
            session.add(row)
            await session.commit()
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
            except WBNetworkError as e:  # ответ не дошёл — WB мог пополнить: считаем потраченным, не повторяем час
                row.status, row.error = "unknown", ("Исход неизвестен, проверьте бюджет в кабинете WB: " + str(e))[:500]
                log.warning("пополнение кампании %s: исход неизвестен: %s", r.advert_id, e)
            except WBError as e:
                row.status, row.error = "failed", str(e)[:500]
                log.warning("пополнение кампании %s: %s", r.advert_id, e)
            except Exception as e:
                row.status, row.error = "unknown", ("Сбой во время пополнения: " + str(e))[:500]
                log.exception("пополнение кампании %s", r.advert_id)
        session.add(row)
        await session.commit()  # каждую строку сразу: откат цикла не сотрёт сделанные пополнения
        done += 1
        if row.status in ("done", "unknown"):
            from . import notify
            await notify.send(f"{'💰' if row.status == 'done' else '⚠️'} Пополнение кампании {r.advert_id}: {amount:g} ₽ — "
                              + ("сделано" if row.status == "done" else row.error), seller=seller)
    return done
