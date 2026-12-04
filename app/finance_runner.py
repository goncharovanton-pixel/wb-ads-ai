"""Финансы: сбор детального отчёта о реализации и отчёт о прибыли по товарам."""
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import delete, select

from . import finance
from .crypto import decrypt
from .models import AdDay, FinanceDay, Product, SaleDay, Seller
from .wb_client import WBClient

HISTORY_DAYS = 90
_last_sync: dict[int, datetime] = {}


async def sync_finance(session, seller: Seller, min_interval_hours: float = 0) -> int:
    last = _last_sync.get(seller.id)
    if min_interval_hours and last and datetime.now(timezone.utc) - last < timedelta(hours=min_interval_hours):
        return 0
    client = WBClient(decrypt(seller.token_enc), seller.id)
    date_from = (date.today() - timedelta(days=HISTORY_DAYS)).isoformat()
    rows = finance.report_days(await client.finance_report(date_from, date.today().isoformat()))
    await session.execute(delete(FinanceDay).where(FinanceDay.seller_id == seller.id))
    for r in rows:
        session.add(FinanceDay(seller_id=seller.id, **r))
    await session.commit()
    _last_sync[seller.id] = datetime.now(timezone.utc)
    return len(rows)


async def get_report(session, seller_id: int, days: int = 30) -> dict:
    since = (date.today() - timedelta(days=days)).isoformat()
    fin = [{c.name: getattr(r, c.name) for c in r.__table__.columns}
           for r in (await session.scalars(select(FinanceDay).where(
               FinanceDay.seller_id == seller_id, FinanceDay.day >= since))).all()]
    costs = {p.nm_id: p.cost_price for p in (await session.scalars(
        select(Product).where(Product.seller_id == seller_id))).all()}
    ads: dict[int, float] = {}
    for a in (await session.scalars(select(AdDay).where(AdDay.seller_id == seller_id, AdDay.day >= since))).all():
        ads[a.nm_id] = ads.get(a.nm_id, 0.0) + a.spend
    articles = {s.nm_id: s.article for s in (await session.scalars(
        select(SaleDay).where(SaleDay.seller_id == seller_id))).all() if s.article}
    report = finance.profit_report(fin, costs, ads, articles)
    report["period"] = {"days": days, "from": since, "to": date.today().isoformat(),
                        "last_report_day": max((r["day"] for r in fin), default=None)}
    return report
