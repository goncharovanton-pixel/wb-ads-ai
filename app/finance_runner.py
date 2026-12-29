"""Финансы: сбор детального отчёта о реализации и отчёт о прибыли по товарам."""
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import delete, select

from . import economics, finance, taxes
from .cost_history import CostBook
from .crypto import decrypt
from .models import AdDay, CostPrice, DeductionDay, FinanceDay, TaxRate, Product, RuleRow, SaleDay, Seller
from .wb_client import WBClient

import logging
log = logging.getLogger("wbads.finance")

HISTORY_DAYS = 90
_last_sync: dict[int, datetime] = {}


async def sync_finance(session, seller: Seller, min_interval_hours: float = 0) -> int:
    last = _last_sync.get(seller.id)
    if min_interval_hours and last and datetime.now(timezone.utc) - last < timedelta(hours=min_interval_hours):
        return 0
    client = WBClient(decrypt(seller.token_enc), seller.id)
    date_from = (date.today() - timedelta(days=HISTORY_DAYS)).isoformat()
    raw = await client.finance_report(date_from, date.today().isoformat())
    sale = next((r for r in raw or [] if "продажа" in str(r.get("docTypeName") or r.get("doc_type_name") or "").lower()), None)
    if sale:  # названия полей (без значений): WB меняет их, а по ним считается разбор комиссии и валюта
        log.info("финотчёт, кабинет %s, поля строки продажи: %s", seller.id, ",".join(sorted(sale)))
    raw = await _in_rubles(session, seller, raw)
    rows = finance.report_days(raw)
    await session.execute(delete(FinanceDay).where(FinanceDay.seller_id == seller.id))
    await session.execute(delete(DeductionDay).where(DeductionDay.seller_id == seller.id))
    for r in rows:
        session.add(FinanceDay(seller_id=seller.id, **r))
    for r in finance.deduction_types(raw):
        session.add(DeductionDay(seller_id=seller.id, **r))
    from . import coverage
    await coverage.mark_ok(session, seller.id, "finance")
    await session.commit()
    _last_sync[seller.id] = datetime.now(timezone.utc)
    await update_economics(session, seller.id)
    return len(rows)


async def _in_rubles(session, seller: Seller, raw: list) -> list:
    """Кабинет другой страны (WB Беларусь — BYN): отчёт в валюте расчётов -> рубли по курсу ЦБ на день строки.
    Валюту берём из отчёта (currency_name) и запоминаем в кабинете — её видно в панели."""
    from collections import Counter
    from . import fx
    found = Counter(fx.code(finance.row_currency(r)) for r in raw or [] if finance.row_currency(r))
    if not found:
        return raw
    cur = found.most_common(1)[0][0]
    if cur is None:
        log.warning("кабинет %s: валюта отчёта не распознана: %s", seller.id, list(found)[:3])
        return raw
    seller.currency = cur
    if cur == "RUB":
        return raw
    days = sorted(d for d in (finance.row_day(r) for r in raw) if len(d) == 10)
    rate = await fx.rates(session, cur, days[0], days[-1])
    return finance.to_rub(raw, rate)


ECON_DAYS = 30


async def tax_book(session, seller_id: int) -> taxes.TaxBook:
    return taxes.TaxBook({"valid_from": t.valid_from, "mode": t.mode, "rate": t.rate, "vat_rate": t.vat_rate,
                          "base": t.base} for t in (await session.scalars(
                              select(TaxRate).where(TaxRate.seller_id == seller_id))).all())


async def cost_book(session, seller_id: int) -> CostBook:
    return CostBook((c.nm_id, c.valid_from, c.cost) for c in (await session.scalars(
        select(CostPrice).where(CostPrice.seller_id == seller_id))).all())


async def economics_rows(session, seller_id: int) -> tuple[dict, list[dict]]:
    """Финотчёт за 30 дней и юнит-экономика каждого товара."""
    rule = await session.get(RuleRow, seller_id)
    share = rule.profit_share if rule else 30.0
    report = await get_report(session, seller_id, ECON_DAYS)
    tax_now = (await tax_book(session, seller_id)).at(date.today().isoformat())
    products = {p.nm_id: p for p in (await session.scalars(
        select(Product).where(Product.seller_id == seller_id))).all()}
    rows = []
    for p in report["products"]:
        prod = products.get(p["nm_id"])
        econ = economics.unit_economics(p, prod.cost_price if prod else None, share, tax_now)
        target, source = economics.target_drr(econ, prod.target_drr if prod else None)
        rows.append({**econ, "nm_id": p["nm_id"], "article": p["article"], "abc": p["abc_revenue"],
                     "revenue": p["revenue"], "ads": p["ads"], "fact_drr": p["drr_pct"],
                     "profit": p["profit"], "manual_drr": prod.target_drr if prod else None,
                     "target_drr": target, "target_source": source,
                     "buyout_pct": prod.buyout_pct if prod else None,
                     "stock_days": prod.stock_days if prod else None})
    return {"profit_share": share, "period": report["period"], "tax_label": taxes.label(tax_now)}, rows


async def update_economics(session, seller_id: int) -> int:
    """Записывает маржу до рекламы и ДРР безубыточности в товары: их берёт движок ставок."""
    _, rows = await economics_rows(session, seller_id)
    products = {p.nm_id: p for p in (await session.scalars(
        select(Product).where(Product.seller_id == seller_id))).all()}
    for r in rows:
        prod = products.get(r["nm_id"])
        if prod is None:
            prod = Product(seller_id=seller_id, nm_id=r["nm_id"])
            session.add(prod)
        prod.margin = r["margin_unit"]
        prod.margin_gross = r.get("gross_unit")
        prod.breakeven_drr, prod.recommended_drr = r["breakeven_drr"], r["recommended_drr"]
    await session.commit()
    return len(rows)


async def get_report(session, seller_id: int, days: int = 30) -> dict:
    from .runner import msk_now
    today = msk_now().date()  # период тот же, что у сводки: days закрытых суток МСК, последние — вчера
    since, until = (today - timedelta(days=days)).isoformat(), (today - timedelta(days=1)).isoformat()
    fin = [{c.name: getattr(r, c.name) for c in r.__table__.columns}
           for r in (await session.scalars(select(FinanceDay).where(
               FinanceDay.seller_id == seller_id, FinanceDay.day >= since, FinanceDay.day <= until))).all()]
    costs = await cost_book(session, seller_id)
    ads: dict[int, float] = {}
    for a in (await session.scalars(select(AdDay).where(AdDay.seller_id == seller_id, AdDay.day >= since, AdDay.day <= until))).all():
        ads[a.nm_id] = ads.get(a.nm_id, 0.0) + a.spend
    articles = {s.nm_id: s.article for s in (await session.scalars(
        select(SaleDay).where(SaleDay.seller_id == seller_id))).all() if s.article}
    report = finance.profit_report(fin, costs, ads, articles, await tax_book(session, seller_id))
    # сравнение режимов на тех же продажах: сколько налогов и прибыли было бы при каждом
    compare = []
    for pr in taxes.PRESETS:
        t = finance.profit_report(fin, costs, ads, articles, taxes.TaxBook([{"valid_from": "2000-01-01", "base": "revenue", **pr}]))["totals"]
        compare.append({**pr, "label": taxes.label(pr), "tax": t["tax"], "vat": t["vat"], "profit": t["profit"],
                        "tax_pct_revenue": t["tax_pct_revenue"], "tax_pct_profit": t["tax_pct_profit"]})
    report["tax_compare"] = compare
    # удержания по названиям за период: сколько и к какому виду сервис их отнёс
    kinds: dict[tuple[str, str], float] = {}
    for d in (await session.scalars(select(DeductionDay).where(
            DeductionDay.seller_id == seller_id, DeductionDay.day >= since, DeductionDay.day <= until))).all():
        kinds[(d.name, d.kind)] = kinds.get((d.name, d.kind), 0.0) + d.amount
    report["deductions"] = sorted(({"name": n, "kind": k, "amount": round(v, 2)} for (n, k), v in kinds.items()),
                                  key=lambda x: -abs(x["amount"]))
    from . import coverage
    _, gaps = await coverage.known_days(session, seller_id, "ads", since, until)
    report["ads_gaps"] = coverage.gap_text(gaps)  # непусто — расход на рекламу неполный, прибыль завышена
    report["period"] = {"days": days, "from": since, "to": until,
                        "last_report_day": max((r["day"] for r in fin), default=None)}
    return report
