"""API новой главной: /api/home, разбор проблемы, гипотезы, журнал, реклама Ozon отдельно от продаж.

Просмотр ничего не меняет: GET только читает базу сервиса, на площадку не ходит и в базу не пишет."""
import json
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from . import coverage, dashboard, home, notices, ozon_client, ozon_runner, runner
from . import main as m
from .auth import Principal
from .crypto import decrypt, encrypt
from .db import get_session
from .models import (ActionLog, AdCampaignDay, AdDay, BidChange, BudgetTopup, CapPause, Decision, FunnelDay, Hypothesis, Item, Product,
                     SaleDay, Seller, SourceState, now)

log = logging.getLogger("app")
router = APIRouter()
STALE_H = 6          # данные старше — показываем «задержка»
LOADING_H = 3        # первая загрузка нового магазина
SUMS = ("spend", "views", "clicks", "atbs", "orders", "order_sum")


def _utc(t: Optional[datetime]) -> Optional[datetime]:
    return t if t is None or t.tzinfo else t.replace(tzinfo=timezone.utc)


def _days(days: int) -> int:
    if days not in dashboard.PERIODS:
        raise HTTPException(422, "Период: " + ", ".join(map(str, dashboard.PERIODS)) + " дней")
    return days


async def _sellers(session, user: Principal) -> list[Seller]:
    return list((await session.scalars(select(Seller).where(Seller.account_id == user.account_id).order_by(Seller.id))).all())


def _ads_state(x: Seller, ads_loaded: bool) -> tuple[str, Optional[str]]:
    """(ok / off / denied / unsupported, пояснение). ok — расход загружается сервисом."""
    sc = json.loads(x.scopes) if x.scopes else {}
    if x.platform == "ozon" and not ads_loaded:
        if not x.perf_enc:
            return "off", "реклама Ozon не подключена"
        if sc.get("performance") is False:
            return "denied", "Ozon не принимает ключ Performance API"
        if sc.get("performance") is not True:  # Ozon не ответил на проверку
            return "unsupported", "ключ рекламы сохранён, но ещё не проверен; расходы Ozon не загружаются"
        return "unsupported", f"ключ рекламы принят, но {ozon_runner.PERF_UNCONFIRMED}; расходы Ozon не загружаются"
    if x.platform == "wb" and sc.get("promotion") is False:
        return "denied", "в токене WB нет категории «Продвижение»"
    return "ok", None


async def _campaigns(session, seller_id: int, start: str, end: str, advert_id: Optional[int] = None) -> list[dict]:
    q = select(AdCampaignDay.advert_id, *(func.sum(getattr(AdCampaignDay, k)) for k in SUMS)).where(
        AdCampaignDay.seller_id == seller_id, AdCampaignDay.day >= start, AdCampaignDay.day <= end).group_by(AdCampaignDay.advert_id)
    if advert_id is not None:
        q = q.where(AdCampaignDay.advert_id == advert_id)
    names = {i.advert_id: (i.name, i.status) for i in (await session.scalars(select(Item).where(Item.seller_id == seller_id))).all()}
    return [{"advert_id": r[0], "name": names.get(r[0], ("", None))[0], "status": names.get(r[0], ("", None))[1],
             **{k: r[i + 1] or 0 for i, k in enumerate(SUMS)}} for r in (await session.execute(q)).all()]


class Shop:
    """Магазин, его сводка и состояние источников за период."""

    def __init__(self, seller: Seller):
        self.x, self.d, self.states, self.error = seller, None, {}, None

    async def load(self, session, days: int, user: Principal, compare_from: Optional[str]):
        x = self.x
        self.states = await coverage.states(session, x.id)
        try:
            self.d = await m.dashboard_view(x.id, days, user, session, compare_from)
        except HTTPException:
            raise
        except Exception:
            log.exception("главная, кабинет %s", x.id)
            self.error = "сводка не собрана"
        self.ads_state, self.ads_note = _ads_state(x, bool(self.d and (self.d["totals"]["ads_days"] or self.d["totals"].get("ad_spend_known"))))
        if self.ads_note is None and self.d and not self.d["totals"]["ads_known"]:
            self.ads_note = self.d["gaps"]["ads"] or "отчёт неполный"
        if self.d and user.is_owner:
            priced = set((await session.scalars(select(Product.nm_id).where(Product.seller_id == x.id, Product.cost_price.is_not(None)))).all())
            for p in self.d["products"]:
                p["has_cost"] = p["nm_id"] in priced
        return self

    @property
    def loading(self) -> bool:
        """Только что добавлен, первая загрузка ещё идёт и не падала."""
        return (not self.states and self.x.last_sync is None and not self.x.last_error
                and (now() - _utc(self.x.created_at)) < timedelta(hours=LOADING_H))

    def row(self) -> dict:
        x = self.x
        return {"id": x.id, "name": x.name, "platform": x.platform, "currency": x.currency, "d": self.d, "halted": x.halted,
                "loading": self.loading, "ads_state": self.ads_state, "ads_note": self.ads_note}

    def _at(self, source: str) -> Optional[datetime]:
        """Время последнего ответа источника; у магазинов, загруженных до отметок, — общее время обновления."""
        st = self.states.get(source)
        return _utc(st["ok_at"]) if st else (_utc(self.x.last_sync) if self.x.platform == "wb" else None)

    def _section(self, source: str, title: str, state: str, note: Optional[str] = None, **values) -> dict:
        at, err = self._at(source), (self.states.get(source) or {}).get("error")
        age = coverage.age_hours(at)
        if err:
            note = "; ".join(filter(None, (note, notices.from_error(err, self.x.platform)["text"])))
        return {"state": state, "note": note, "source": title, "updated_at": at, "delayed": bool(age is not None and age > STALE_H), **values}

    def sections(self, owner: bool) -> dict:
        x, d, pl = self.x, self.d, home.SHORT[self.x.platform]
        if d is None:
            bad = self._section("sales", f"Сводка {pl}", "error", "Не удалось собрать цифры. Повторите позже, данные не потеряны")
            return {k: bad for k in ("orders", "buyouts", "ads", "drr", "stock", "deficit") + (("profit", "payout") if owner else ())}
        t, dl, gaps = d["totals"], d["delta"], d["gaps"]
        sc = json.loads(x.scopes) if x.scopes else {}

        def sales_state():
            if t["known"]:
                return "ok", None
            if t["known_days"]:
                return "partial", gaps["sales"]
            if self.loading:
                return "loading", "первые данные загружаются"
            if x.platform == "ozon" and ozon_runner._refused((self.states.get("sales") or {}).get("error") or ""):
                return "denied", None  # что именно не так с ключом, скажет текст ошибки
            if sc.get("statistics") is False:
                return "denied", "в токене WB нет категории «Статистика»"
            return ("error" if (self.states.get("sales") or {}).get("error") else "none"), "отчёт о заказах не получен"
        ss, sn = sales_state()
        orders = self._section("sales", f"{pl}: отчёт о заказах", ss, sn, value=t["orders_sum"], qty=t["orders_qty"], delta=dl["orders_sum"])
        no_buyouts = d.get("buyouts_known") is False
        buyouts = self._section("sales", f"{pl}: отчёт о выкупах", "unsupported" if no_buyouts else ss,
                                "сервис загружает только заказы Ozon, выкупы и возвраты — нет" if no_buyouts else sn, value=t["sales_qty"], sum=t["sales_sum"], delta=dl["sales_qty"], unit="шт.")
        a_state = self.ads_state if self.ads_state != "ok" else "ok" if t["ads_known"] else "partial" if t["ads_days"] or t.get("ad_spend_known") is not None else "loading" if self.loading else "none"
        ads = self._section("ads", f"{pl}: статистика кампаний", a_state, self.ads_note, value=t["ad_spend"] if t["ads_known"] else t.get("ad_spend_known"), delta=dl["ad_spend"], views=t["ad_views"],
                            clicks=t["ad_clicks"], orders=t["ad_orders"])
        drr = self._section("ads", "Реклама ÷ сумма заказов", "ok" if t["drr"] is not None else "none",
                            None if t["drr"] is not None else (self.ads_note or ("заказы загружены не за все дни" if t["known_days"] and not t["known"] else "заказов нет — делить не на что" if t["known"] and not t["orders_sum"] else sn)),
                            value=t["drr"], delta=dl["drr"], unit="%")
        st, owner_cost = d["stock"], owner and d["stock"].get("cost_value") is not None
        has_stock = bool(d["stock_total"]) or bool((self.states.get("stock") or {}).get("ok_at")) or any(p.get("stock") is not None for p in d["products"])
        priced = owner_cost or st["retail_value"] is not None
        stock = self._section("stock", "По себестоимости" if owner_cost else f"{pl}: по цене продажи", "ok" if has_stock and priced else "none",
                              ("стоимость неизвестна: Ozon отдаёт остатки без цены" + (", укажите себестоимость" if owner else "") if not priced else None) if has_stock else "остатки не загружены",
                              value=(st["cost_value"] if owner_cost else st["retail_value"]) if has_stock else None, qty=st["total"] if has_stock else None,
                              covered=st.get("cost_covered") if owner_cost else None)
        low = [p for p in d["products"] if p.get("days_left") is not None and p["days_left"] < home.LOW_DAYS and p["orders_sum"]]
        deficit = self._section("stock", "Остаток ÷ средние заказы за период", "none" if not has_stock or not t["known_days"] else "ok" if t["known"] else "partial",
                                "нужны заказы и остатки" if not has_stock or not t["known_days"] else None if t["known"] else "часть дней не загружена: товаров может быть больше",
                                value=len(low) if has_stock and t["known_days"] else None, unit="тов.")
        out = {"orders": orders, "buyouts": buyouts, "ads": ads, "drr": drr, "stock": stock, "deficit": deficit}
        if owner:
            fin, cov = d.get("finance") or {}, d.get("profit_coverage_pct")
            why = []
            if d["profit_incomplete"]:
                why.append("часть доходов или расходов неизвестна")
            if d.get("missing_cost"):
                why.append(f"себестоимость не указана у {d['missing_cost']} тов. — оценка завышена")
            known = t["profit"] is not None and bool(cov) and t["known_days"]
            out["profit"] = self._section("finance", "Расчёт: выкупы × маржа − реклама", ("partial" if why else "ok") if known else "none",
                                          ("; ".join(why) or None) if known else "выкупы, удержания и реклама Ozon не загружаются" if no_buyouts else "без расхода на рекламу не посчитать" if not t["ads_days"] and t["known_days"] else "нужны полный отчёт о выкупах и финотчёт", value=t["profit"] if known else None, delta=dl["profit"])
            last = (d.get("finance_period") or {}).get("last_report_day")
            out["payout"] = self._section("finance", f"{pl}: финансовый отчёт", "ok" if last else "none",
                                          f"отчёт закрыт по {last[8:10]}.{last[5:7]}; перевод на счёт сервис не видит" if last else "финотчёта за период нет",
                                          value=fin.get("for_pay") if last else None)
        return out


@router.get("/api/home")
async def home_view(days: int = 7, shop: Optional[int] = None, platform: Optional[str] = None, compare_from: Optional[str] = None,
                    user: Principal = Depends(m.auth), session: AsyncSession = Depends(get_session)):
    """Главный экран: итог, площадки, дни, магазины, проблемы, гипотезы — за days закрытых суток МСК."""
    _days(days)
    if platform not in (None, "wb", "ozon"):
        raise HTTPException(422, "Площадка: wb или ozon")
    mine = await _sellers(session, user)
    if shop is not None:
        mine = [x for x in mine if x.id == shop]
        if not mine:  # чужой или удалённый магазин — как будто его нет
            raise HTTPException(404, "Магазин не найден")
    m._compare_day(compare_from)
    loaded = [await Shop(x).load(session, days, user, compare_from) for x in mine]
    chosen = [s for s in loaded if platform is None or s.x.platform == platform]
    end = runner.msk_now().date() - timedelta(days=1)
    start = end - timedelta(days=days - 1)
    prev_from = m._compare_day(compare_from) or start - timedelta(days=days)
    problems, hyps, shops = [], [], []
    for s in chosen:
        row = s.row()
        camps = await _campaigns(session, s.x.id, start.isoformat(), end.isoformat()) if s.d else []
        found = home.shop_problems(row, days, camps, user.is_owner, m.connection_status(s.x))
        problems += found
        hyps += await _hypotheses(session, s, days)
        shops.append({"id": s.x.id, "name": s.x.name, "platform": s.x.platform, "currency": s.x.currency or "RUB", "halted": s.x.halted,
                      "problems": len(found), "sections": s.sections(user.is_owner)})
    rows = [s.row() for s in chosen]
    return {"period": {"days": days, "from": start, "to": end, "compare_from": prev_from, "compare_to": prev_from + timedelta(days=days - 1),
                       "tz": "Europe/Moscow", "periods": dashboard.PERIODS},
            "scope": {"shop": shop, "platform": platform, "shops": len(chosen)},
            "all_shops": [{"id": x.id, "name": x.name, "platform": x.platform} for x in await _sellers(session, user)],
            "total": home.total(rows) if rows else None, "platforms": home.platforms([s.row() for s in loaded]),
            "daily": home.daily(rows), "shops": shops, "problems": home.rank(problems),
            "hypotheses": sorted(hyps, key=lambda h: (("proposed", "check", "insufficient", "confirmed", "rejected").index(h["status"]), -(h.get("events") or 0))),
            "statuses": home.STATUS_RU, "can_edit": user.is_owner}


# ---------- разбор проблемы ----------

async def _facts(session, seller_id: int, nm_ids: list[int], start: str, end: str, owner: bool, buyouts: bool = True) -> dict[int, dict]:
    """Заказы, выкупы, реклама, остаток и (для руководителя) себестоимость товаров за период."""
    out = {nm: {"nm_id": nm, "orders_qty": 0, "orders_sum": 0.0, **({"sales_qty": 0} if buyouts else {}), "spend": 0.0, "clicks": 0, "ad_orders": 0} for nm in nm_ids}
    for r in (await session.scalars(select(SaleDay).where(SaleDay.seller_id == seller_id, SaleDay.day >= start, SaleDay.day <= end,
                                                          SaleDay.nm_id.in_(nm_ids)))).all():
        x = out[r.nm_id]
        x["orders_qty"] += r.orders_qty or 0
        x["orders_sum"] += r.orders_sum or 0
        if buyouts:
            x["sales_qty"] += r.sales_qty or 0
        x["article"] = x.get("article") or r.article
    for r in (await session.scalars(select(AdDay).where(AdDay.seller_id == seller_id, AdDay.day >= start, AdDay.day <= end, AdDay.nm_id.in_(nm_ids)))).all():
        x = out[r.nm_id]
        x["spend"] += r.spend or 0
        x["clicks"] += r.clicks or 0
        x["ad_orders"] += r.orders or 0
    for p in (await session.scalars(select(Product).where(Product.seller_id == seller_id, Product.nm_id.in_(nm_ids)))).all():
        x = out[p.nm_id]
        x["article"], x["title"] = p.vendor_code or x.get("article"), p.title
        if owner:
            x["cost_price"] = p.cost_price
    return out


async def _product_funnel(session, seller_id: int, nm_ids: list[int], start: str, end: str) -> tuple[dict, int]:
    q = select(func.sum(FunnelDay.open_count), func.sum(FunnelDay.cart_count), func.sum(FunnelDay.order_count), func.count(FunnelDay.day.distinct())).where(
        FunnelDay.seller_id == seller_id, FunnelDay.nm_id.in_(nm_ids), FunnelDay.day >= start, FunnelDay.day <= end)
    o, c, r, n = (await session.execute(q)).one()
    return {"open_count": o or 0, "cart_count": c or 0, "order_count": r or 0}, n


@router.get("/api/sellers/{seller_id}/problem")
async def problem_view(seller_id: int, id: str, days: int = 7, compare_from: Optional[str] = None, user: Principal = Depends(m.auth),
                       session: AsyncSession = Depends(get_session)):
    """Причина одной проблемы: конкретные кампании или товары, цифры и воронка. Проблема пересчитывается заново."""
    _days(days)
    s = await Shop(await m.seller_or_404(seller_id, session)).load(session, days, user, compare_from)
    end = runner.msk_now().date() - timedelta(days=1)
    a, b = (end - timedelta(days=days - 1)).isoformat(), end.isoformat()
    pf = m._compare_day(compare_from) or end - timedelta(days=2 * days - 1)
    pa, pb = pf.isoformat(), (pf + timedelta(days=days - 1)).isoformat()
    camps = await _campaigns(session, seller_id, a, b)
    p = next((p for p in home.shop_problems(s.row(), days, camps, user.is_owner, m.connection_status(s.x)) if p["id"] == id), None)
    if p is None:
        return {"problem": None, "shop": s.x.name, "note": "За выбранный период этой проблемы нет: данные обновились или период другой."}
    out = {"problem": p, "shop": s.x.name, "period": {"days": days, "from": a, "to": b, "compare_from": pa, "compare_to": pb}, "products": []}
    if p["kind"] == "ads_no_orders":
        aid = p["advert_id"]
        cur = next(c for c in camps if c["advert_id"] == aid)
        ads_prev, _ = await coverage.known_days(session, seller_id, "ads", pa, pb)
        prev_rows = await _campaigns(session, seller_id, pa, pb, aid)
        prev = prev_rows[0] if prev_rows and len(ads_prev) == days else None
        out["campaign"] = cur
        out["funnel"] = home.funnel([("views", "Показы"), ("clicks", "Клики"), ("atbs", "Корзины"), ("orders", "Заказы")], cur, prev)
        out["attribution"] = home.ATTRIBUTION
        nms = list((await session.scalars(select(AdCampaignDay.nm_id.distinct()).where(
            AdCampaignDay.seller_id == seller_id, AdCampaignDay.advert_id == aid, AdCampaignDay.day >= a, AdCampaignDay.day <= b))).all())
        facts = await _facts(session, seller_id, nms, a, b, user.is_owner)
        in_camp = {r[0]: r[1:] for r in (await session.execute(select(AdCampaignDay.nm_id, func.sum(AdCampaignDay.spend), func.sum(AdCampaignDay.clicks), func.sum(AdCampaignDay.orders)).where(
            AdCampaignDay.seller_id == seller_id, AdCampaignDay.advert_id == aid, AdCampaignDay.day >= a, AdCampaignDay.day <= b).group_by(AdCampaignDay.nm_id))).all()}
        for nm, (sp, cl, od) in in_camp.items():
            facts[nm].update(spend=sp or 0, clicks=cl or 0, ad_orders=od or 0)
        out["products"] = sorted(facts.values(), key=lambda x: -x["spend"])
        out["orders_known"] = s.d["totals"]["known"]
    elif p.get("nm_ids"):
        facts = await _facts(session, seller_id, p["nm_ids"], a, b, user.is_owner, s.d.get("buyouts_known") is not False)
        for q in s.d["products"]:
            if q["nm_id"] in facts:
                facts[q["nm_id"]].update({k: q.get(k) for k in ("stock", "days_left", "prev_orders_sum", "orders_delta")},
                                         **({"profit": q.get("profit")} if user.is_owner else {}))
        order = {"deficit": lambda x: x["days_left"], "loss": lambda x: x["profit"], "orders_drop": lambda x: x["orders_sum"] - x["prev_orders_sum"]}[p["kind"]]
        out["products"] = sorted(facts.values(), key=order)
        if p["kind"] == "orders_drop":
            cur, n1 = await _product_funnel(session, seller_id, p["nm_ids"], a, b)
            prev, n2 = await _product_funnel(session, seller_id, p["nm_ids"], pa, pb)
            if n1 == days:
                out["funnel"] = home.funnel([("open_count", "Открыли карточку"), ("cart_count", "Корзина"), ("order_count", "Заказ")], cur, prev if n2 == days else None)
    return out


# ---------- гипотезы ----------

async def _pairs(session, seller_id: int, model, num, den, a, b, pa, pb) -> list[dict]:
    rows: dict[int, dict] = {}
    for side, lo, hi in (("cur", a, b), ("prev", pa, pb)):
        for nm, k, n, d in (await session.execute(select(model.nm_id, func.sum(getattr(model, num)), func.sum(getattr(model, den)), func.count(model.day.distinct())).where(
                model.seller_id == seller_id, model.day >= lo, model.day <= hi).group_by(model.nm_id))).all():
            rows.setdefault(nm, {"nm_id": nm, "cur": {}, "prev": {}})[side] = {num: k or 0, den: n or 0, "days": d}
    return [r for r in rows.values() if r["cur"] and r["prev"]]


async def _suggest(session, s: Shop, days: int) -> list[dict]:
    """Гипотезы по полным периодам. Неполный отчёт — гипотез нет: падение могло быть пропуском данных."""
    if s.d is None or s.x.platform != "wb":
        return []
    d, t, out = s.d, s.d["totals"], []
    a, b, pa, pb = d["from"], d["to"], d["previous"][0]["day"], d["previous"][-1]["day"]
    period = {"from": a, "to": b, "compare_from": pa, "compare_to": pb}
    if t["ads_known"] and all(r["ads_known"] for r in d["previous"]):
        out += home.hypotheses("ctr", await _pairs(session, s.x.id, AdDay, "clicks", "views", a, b, pa, pb), period)
    for kind in ("cart", "order"):
        h = home.HYP[kind]
        rows = await _pairs(session, s.x.id, FunnelDay, h["num"], h["den"], a, b, pa, pb)
        out += home.hypotheses(kind, [r for r in rows if r["cur"]["days"] == days and r["prev"]["days"] == days], period)
    names = {p["nm_id"]: p.get("article") for p in d["products"]}
    for h in out:
        h["article"] = names.get(h["nm_id"]) or str(h["nm_id"])
    return out


async def _measure(session, h: Hypothesis, data: dict) -> dict:
    kind = home.HYP[data["kind"]]
    model = AdDay if data["kind"] == "ctr" else FunnelDay
    start = (_utc(h.created_at).astimezone(runner.MSK).date() + timedelta(days=1)).isoformat()
    end = (runner.msk_now().date() - timedelta(days=1)).isoformat()
    num, den = (await session.execute(select(func.sum(getattr(model, kind["num"])), func.sum(getattr(model, kind["den"]))).where(
        model.seller_id == h.seller_id, model.nm_id == data["nm_id"], model.day >= start, model.day <= end))).one()
    if start > end:
        full = 0
    elif data["kind"] == "ctr":
        full = len((await coverage.known_days(session, h.seller_id, "ads", start, end))[0])
    else:
        full = await session.scalar(select(func.count(FunnelDay.day.distinct())).where(
            FunnelDay.seller_id == h.seller_id, FunnelDay.nm_id == data["nm_id"], FunnelDay.day >= start, FunnelDay.day <= end))
    return home.measure(data["kind"], data["base"], num or 0, den or 0, full)


async def _hyp_out(session, h: Hypothesis) -> dict:
    data = json.loads(h.data)
    return {**data, "id": h.id, "status": h.status, "note": h.note, "user": h.user, "created_at": h.created_at, "decided_at": h.decided_at,
            "check": await _measure(session, h, data) if h.status == "check" else data.get("result")}


async def _hypotheses(session, s: Shop, days: int, limit: int = 5) -> list[dict]:
    tag = {"shop_id": s.x.id, "shop": s.x.name, "platform": s.x.platform}
    saved = (await session.scalars(select(Hypothesis).where(Hypothesis.seller_id == s.x.id).order_by(Hypothesis.id.desc()).limit(20))).all()
    fresh = now() - timedelta(days=30)  # решённую недавно гипотезу заново не предлагаем
    busy = {h.key for h in saved if h.status == "check" or _utc(h.created_at) > fresh}
    new = [h for h in await _suggest(session, s, days) if h["key"] not in busy][:limit]
    return [{**h, **tag} for h in new] + [{**await _hyp_out(session, h), **tag} for h in saved]


class HypIn(BaseModel):
    key: str = Field(min_length=3, max_length=80)
    days: int = 7
    compare_from: Optional[str] = None
    action: str = Field(pattern="^(check|rejected)$")


class HypPatch(BaseModel):
    status: str = Field(pattern="^(confirmed|rejected|insufficient)$")
    note: str = Field(default="", max_length=500)


@router.post("/api/sellers/{seller_id}/hypotheses")
async def hypothesis_take(seller_id: int, body: HypIn, user: Principal = Depends(m.owner), session: AsyncSession = Depends(get_session)):
    """Взять гипотезу на проверку или отклонить. Наблюдение берём из своего расчёта, а не из запроса. На площадку ничего не уходит."""
    s = await Shop(await m.seller_or_404(seller_id, session)).load(session, _days(body.days), user, body.compare_from)
    if await session.scalar(select(Hypothesis.id).where(Hypothesis.seller_id == seller_id, Hypothesis.key == body.key, Hypothesis.status == "check")):
        raise HTTPException(409, "Эта гипотеза уже на проверке")
    h = next((h for h in await _suggest(session, s, body.days) if h["key"] == body.key), None)
    if h is None:
        raise HTTPException(409, "Данные обновились, этой гипотезы больше нет. Обновите страницу.")
    if body.action == "check" and h["status"] != "proposed":
        raise HTTPException(409, "Данных пока недостаточно, чтобы начинать проверку")
    row = Hypothesis(seller_id=seller_id, key=h["key"], status=body.action, data=json.dumps(h, ensure_ascii=False), user=user.login,
                     decided_at=now() if body.action == "rejected" else None)
    session.add(row)
    await m.audit(session, user, "Гипотеза взята на проверку" if body.action == "check" else "Гипотеза отклонена", f"{h['title']}, {h['article']}", seller_id)
    await session.commit()
    return await _hyp_out(session, row)


@router.patch("/api/sellers/{seller_id}/hypotheses/{hid}")
async def hypothesis_close(seller_id: int, hid: int, body: HypPatch, user: Principal = Depends(m.owner), session: AsyncSession = Depends(get_session)):
    row = await session.get(Hypothesis, hid)
    if row is None or row.seller_id != seller_id:
        raise HTTPException(404, "Гипотеза не найдена")
    if row.status != "check":
        raise HTTPException(409, "Решение по этой гипотезе уже принято")
    data = json.loads(row.data)
    res = await _measure(session, row, data)
    if body.status == "confirmed" and not res["enough"]:
        raise HTTPException(409, "Подтвердить пока нельзя. " + res["note"])
    row.status, row.note, row.decided_at = body.status, body.note.strip() or None, now()
    row.data = json.dumps({**data, "result": res}, ensure_ascii=False)
    await m.audit(session, user, "Гипотеза: " + home.STATUS_RU[body.status].lower(), f"{data['title']}, {data['article']}", seller_id)
    await session.commit()
    return await _hyp_out(session, row)


# ---------- журнал: только то, что действительно произошло ----------

BY = {"auto": "автопилот", "user": "вручную", "external": "вне сервиса"}
CAP = {"confirmed": ("Кампания остановлена до завтра: достигнут потолок расхода", "ok"), "failed": ("Не удалось остановить кампанию по потолку расхода", "fail"),
       "ambiguous": ("Остановка кампании по потолку: исход неизвестен", "unknown"), "resumed": ("Кампания запущена снова: новые сутки", "ok"),
       "released": ("Кампания оставлена как есть: сервис её не запускает", "info"), "attempt": ("Остановка кампании по потолку: ждём ответ", "unknown"),
       "resuming": ("Запуск кампании: ждём ответ", "unknown")}
TOPUP = {"done": ("Бюджет кампании пополнен", "ok"), "dry_run": ("Проба пополнения: режим советов, деньги не списаны", "info"), "failed": ("Пополнение не прошло", "fail"),
         "unknown": ("Пополнение: исход неизвестен, проверьте в кабинете", "unknown"), "pending": ("Пополнение: ждём ответ", "unknown")}


WORDS = {"daily_cap": "потолок расхода в сутки", "autopilot": "автопилот", "reviews_mode": "ответы на отзывы", "reviews_auto_min": "автоответ от оценки",
         "reviews_days": "отзывы не старше, дней", "chat_mode": "чаты", "reply_style": "стиль ответов", "name": "название", "None": "нет", "True": "вкл.", "False": "выкл."}


def _plain(text: Optional[str]) -> Optional[str]:
    """Имена полей в журнале настроек — словами."""
    return re.sub(r"\b(" + "|".join(WORDS) + r")\b", lambda x: WORDS[x[0]], text) if text and " → " in text else text


@router.get("/api/home/journal")
async def journal(shop: Optional[int] = None, platform: Optional[str] = None, limit: int = 30, user: Principal = Depends(m.auth), session: AsyncSession = Depends(get_session)):
    names = {x.id: x for x in await _sellers(session, user) if (shop is None or x.id == shop) and (platform is None or x.platform == platform)}
    if shop is not None and not names:
        raise HTTPException(404, "Магазин не найден")
    ids, limit, out = list(names), max(1, min(200, limit)), []

    def add(t, sid, title, result="ok", detail=None, who=None):
        x = names.get(sid)
        out.append({"time": _utc(t), "shop_id": sid, "shop": x.name if x else None, "platform": x.platform if x else None, "title": title,
                    "result": result, "detail": detail, "who": who})
    last = lambda model: select(model).where(model.seller_id.in_(ids)).order_by(model.id.desc()).limit(limit)  # noqa: E731
    for r in (await session.scalars(last(BidChange))).all():
        add(r.created_at, r.seller_id, f"Ставка {(r.old_bid or 0):g} → {r.new_bid:g} ₽, кампания {r.advert_id}", "ok", r.reason, r.user or BY.get(r.source, r.source))
    for r in (await session.scalars(last(Decision).where(Decision.error.is_not(None)))).all():
        add(r.created_at, r.seller_id, f"Ставка {r.old_bid:g} → {r.new_bid:g} ₽ не применена, кампания {r.advert_id}", "fail", r.error, "сервис")
    if user.is_owner:  # деньги и действия людей — руководителю
        for r in (await session.scalars(last(BudgetTopup))).all():
            title, res = TOPUP.get(r.status, (r.status, "info"))
            add(r.created_at, r.seller_id, f"{title}: {r.amount:g} ₽, кампания {r.advert_id}", res, r.error or r.reason, "сервис")
        for r in (await session.scalars(last(CapPause))).all():
            title, res = CAP.get(r.state, (r.state, "info"))
            add(r.updated_at or r.created_at, r.seller_id, f"{title}, №{r.advert_id}", res, r.error, "сервис")
        q = select(ActionLog).where(ActionLog.account_id == user.account_id).order_by(ActionLog.id.desc()).limit(limit)
        q = q.where(ActionLog.seller_id.in_(ids)) if shop is not None or platform is not None else q.where(
            ActionLog.seller_id.in_(ids) | ActionLog.seller_id.is_(None))
        for r in (await session.scalars(q)).all():
            add(r.created_at, r.seller_id, r.action, "ok", _plain(r.details), r.user)
    for r in (await session.scalars(select(SourceState).where(SourceState.seller_id.in_(ids), SourceState.error.is_not(None)))).all():
        n = notices.from_error(r.error, names[r.seller_id].platform)
        name = {"sales": "заказы", "ads": "реклама", "stock": "остатки", "finance": "финотчёт"}.get(r.source, r.source)
        add(r.error_at, r.seller_id, f"Не обновились данные: {name}", "fail", n["text"], "сервис")
    out.sort(key=lambda e: e["time"] or datetime(1970, 1, 1, tzinfo=timezone.utc), reverse=True)
    return out[:limit]


# ---------- реклама Ozon: отдельно от продаж ----------

class PerfIn(BaseModel):
    client_id: str = Field(min_length=3, max_length=200)
    client_secret: str = Field(min_length=3, max_length=300)


class OzonKeyIn(BaseModel):
    api_key: str = Field(min_length=10, max_length=200)


async def _ozon(seller_id: int, session) -> Seller:
    x = await m.seller_or_404(seller_id, session)
    if x.platform != "ozon":
        raise HTTPException(409, "Это настройка кабинетов Ozon")
    return x


@router.put("/api/sellers/{seller_id}/performance")
async def performance_put(seller_id: int, body: PerfIn, user: Principal = Depends(m.owner), session: AsyncSession = Depends(get_session)):
    """Подключить или заменить ключ рекламы. Не принят — прежний ключ и доступ к продажам остаются."""
    x = await _ozon(seller_id, session)
    cid, secret = body.client_id.strip(), body.client_secret.strip()
    try:
        api = ozon_client.PerfAPI(cid, secret)
        ozon_client.PerfAPI._tokens.pop(api._key, None)  # проверяем ключ сейчас, а не по выданному раньше токену
        await api.check()
    except ozon_client.OzonNetworkError:
        raise HTTPException(502, "Ozon не ответил или прислал непонятный ответ. Ключ не проверен и не сохранён, повторите через минуту.")
    except ozon_client.OzonError:
        raise HTTPException(422, "Ozon не принял Client ID и Client Secret рекламы. Продажи работают как раньше.")
    async with ozon_runner.PERF_LOCK:
        other = await ozon_runner.perf_owner(session, cid, x.id)
        if other is not None:  # после проверки ключа: о занятости узнаёт только тот, у кого есть секрет
            raise HTTPException(409, m._perf_taken(other, user) + " Прежние настройки сохранены.")
        x.perf_enc = encrypt(json.dumps({"client_id": cid, "client_secret": secret}))
        sc = json.loads(x.scopes) if x.scopes else {}
        x.scopes = json.dumps({**sc, "performance": True})
        await m.audit(session, user, "Реклама Ozon подключена", "", seller_id)
        await session.commit()
    return m._connection_out(x)


@router.delete("/api/sellers/{seller_id}/performance")
async def performance_delete(seller_id: int, user: Principal = Depends(m.owner), session: AsyncSession = Depends(get_session)):
    x = await _ozon(seller_id, session)
    if x.perf_enc:
        ozon_client.PerfAPI._tokens.pop(ozon_runner.perf_api(x)._key, None)
    x.perf_enc = None
    x.scopes = json.dumps({**(json.loads(x.scopes) if x.scopes else {}), "performance": "none"})
    await m.audit(session, user, "Реклама Ozon отключена", "", seller_id)
    await session.commit()
    return m._connection_out(x)


@router.put("/api/sellers/{seller_id}/ozon-key")
async def ozon_key_put(seller_id: int, body: OzonKeyIn, user: Principal = Depends(m.owner), session: AsyncSession = Depends(get_session)):
    """Заменить API-ключ продавца. Client ID прежний, поэтому ключ другого магазина Ozon не примет."""
    x = await _ozon(seller_id, session)
    try:
        await ozon_client.SellerAPI(x.ext_id, body.api_key).check()
    except ozon_client.OzonNetworkError:
        raise HTTPException(502, "Ozon не ответил или прислал непонятный ответ. Ключ не проверен и не сохранён, повторите через минуту.")
    except ozon_client.OzonError:
        raise HTTPException(422, "Ozon не принял ключ для этого Client ID. Прежний ключ сохранён.")
    x.token_enc, x.last_error = encrypt(body.api_key.strip()), None
    x.scopes = json.dumps({**(json.loads(x.scopes) if x.scopes else {}), "seller": True})
    x.checked_at = now()
    await m.audit(session, user, "Ключ Ozon заменён", "", seller_id)
    await session.commit()
    return m._connection_out(x)
