"""Веб-приложение: API и панель управления."""
import asyncio
import hmac
import logging
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from typing import Optional

from fastapi import Depends, FastAPI, File, Header, HTTPException, UploadFile
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy import inspect, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from . import advisor, backup, cluster_runner, costs, dashboard, finance_runner, manager, runner, sales_runner
from .auth import ROLES, Principal, check_password, hash_password, make_token, read_token
from . import clusters as cl
from . import engine as eng
from .config import settings
from .crypto import encrypt
from .db import engine, get_session
from .models import (AdDay, Base, BidChange, Cluster, ClusterAction, ClusterConfig, Decision, FinanceDay, Item,
                     Product, SaleDay, Seller, Stock, User, now)

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("app")
INDEX = Path(__file__).parent / "static" / "index.html"


async def _loop(minutes: int, job, name: str):
    while True:
        await asyncio.sleep(max(1, minutes) * 60)
        try:
            await job()
        except Exception:
            log.exception("%s упал", name)


async def _backup():
    try:
        await asyncio.to_thread(backup.run)
    except Exception:
        log.exception("резервная копия не удалась")


def _ensure_columns(conn):
    """Мини-миграция: добавляет колонки, появившиеся после первой версии базы."""
    false = "0" if conn.dialect.name == "sqlite" else "FALSE"
    wanted = {
        "products": {"ai_enabled": f"BOOLEAN DEFAULT {false}",
                     "strategy": "VARCHAR(20) DEFAULT 'balance'", "daily_budget": "FLOAT",
                     "cost_price": "FLOAT", "target_drr": "FLOAT", "breakeven_drr": "FLOAT",
                     "recommended_drr": "FLOAT"},
        "items": {"spend_today": "FLOAT DEFAULT 0", "z_views": "INTEGER", "z_clicks": "INTEGER",
                  "z_orders": "INTEGER", "z_spend": "FLOAT"},
        "finance_days": {"rebill": "FLOAT DEFAULT 0"},
    }
    insp = inspect(conn)
    for table, columns in wanted.items():
        have = {c["name"] for c in insp.get_columns(table)}
        for name, ddl in columns.items():
            if name not in have:
                conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}"))


@asynccontextmanager
async def lifespan(app: FastAPI):
    if not settings.admin_token or not settings.secret_key:
        raise RuntimeError("Задайте ADMIN_TOKEN и SECRET_KEY в окружении")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.run_sync(_ensure_columns)
    tasks = [asyncio.create_task(_loop(settings.cycle_minutes, runner.run_all, "плановый цикл")),
             asyncio.create_task(_loop(settings.bid_cycle_minutes, runner.pace_all, "цикл ставок")),
             asyncio.create_task(_loop(24 * 60, _backup, "резервная копия"))]
    await _backup()  # копия при каждом запуске: перед обновлением версии она особенно нужна
    yield
    for t in tasks:
        t.cancel()


app = FastAPI(title="WB Ads AI", lifespan=lifespan)


bearer = HTTPBearer(auto_error=False)


async def auth(creds: HTTPAuthorizationCredentials = Depends(bearer),
               session: AsyncSession = Depends(get_session)) -> Principal:
    """Кто делает запрос. Токен выдаёт /api/login."""
    p = read_token(creds.credentials) if creds else None
    if p is None:
        raise HTTPException(401, "Войдите заново")
    if p.user_id is not None:  # пользователя могли удалить или сменить ему роль
        user = await session.get(User, p.user_id)
        if user is None:
            raise HTTPException(401, "Пользователь удалён")
        p.role = user.role
    return p


async def owner(user: Principal = Depends(auth)) -> Principal:
    if not user.is_owner:
        raise HTTPException(403, "Доступно только руководителю")
    return user


OWNER_ONLY_PRODUCT_FIELDS = ("margin", "cost_price", "breakeven_drr", "recommended_drr")


def as_dict(obj, skip=("token_enc",)) -> dict:
    return {c.name: getattr(obj, c.name) for c in obj.__table__.columns if c.name not in skip}


async def seller_or_404(seller_id: int, session: AsyncSession) -> Seller:
    seller = await session.get(Seller, seller_id)
    if seller is None:
        raise HTTPException(404, "Кабинет не найден")
    return seller


class SellerIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    token: str = Field(min_length=20)


class SellerPatch(BaseModel):
    autopilot: bool


class RuleIO(BaseModel):
    mode: str = Field(pattern="^(drr|profit)$")
    target_drr: float = Field(gt=0, le=100)
    profit_share: float = Field(gt=0, le=100)
    max_cpm: float = Field(gt=0)
    max_cpc: float = Field(gt=0)
    step_pct: float = Field(gt=0, le=50)
    min_clicks: int = Field(ge=1)
    min_views: int = Field(ge=1)
    low_stock_days: float = Field(ge=0)
    window_days: int = Field(ge=1, le=31)


class ProductIO(BaseModel):
    nm_id: int
    margin: Optional[float] = None
    buyout_pct: float = Field(default=100, gt=0, le=100)
    stock_days: Optional[float] = Field(default=None, ge=0)
    ai_enabled: bool = False
    strategy: str = Field(default="balance", pattern="^(balance|launch|growth|hold|clearance)$")
    daily_budget: Optional[float] = Field(default=None, ge=0)
    cost_price: Optional[float] = Field(default=None, ge=0)
    target_drr: Optional[float] = Field(default=None, ge=0, le=100)  # своя цель ДРР; пусто — от себестоимости


@app.get("/")
async def index():
    return FileResponse(INDEX)


class LoginIn(BaseModel):
    login: str = Field(min_length=1, max_length=100)
    password: str = Field(min_length=1, max_length=200)


@app.post("/api/login")
async def login(body: LoginIn, session: AsyncSession = Depends(get_session)):
    name = body.login.strip().lower()
    if name == "admin" and hmac.compare_digest(body.password.encode(), settings.admin_token.encode()):
        p = Principal(None, "admin", "owner")
    else:
        user = await session.scalar(select(User).where(User.login == name))
        if user is None or not check_password(body.password, user.password_hash):
            raise HTTPException(401, "Неверный логин или пароль")
        p = Principal(user.id, user.login, user.role, user.account_id)
    return {"token": make_token(p), "login": p.login, "role": p.role}


@app.get("/api/state")
async def state(user: Principal = Depends(auth)):
    return {"dry_run": settings.dry_run, "cycle_minutes": settings.cycle_minutes,
            "bid_cycle_minutes": settings.bid_cycle_minutes,
            "ai": bool(settings.llm_api_key), "login": user.login, "role": user.role,
            "role_name": ROLES[user.role]}


# ---------- пользователи (только руководитель) ----------

class UserIn(BaseModel):
    login: str = Field(min_length=3, max_length=100, pattern=r"^[A-Za-z0-9._-]+$")
    name: str = Field(default="", max_length=200)
    role: str = Field(pattern="^(owner|manager)$")
    password: str = Field(min_length=8, max_length=200)


@app.get("/api/users")
async def users(user: Principal = Depends(owner), session: AsyncSession = Depends(get_session)):
    rows = (await session.scalars(select(User).where(User.account_id == user.account_id)
                                  .order_by(User.id))).all()
    return [as_dict(u, skip=("password_hash",)) for u in rows]


@app.post("/api/users")
async def add_user(body: UserIn, user: Principal = Depends(owner), session: AsyncSession = Depends(get_session)):
    login_ = body.login.lower()
    if login_ == "admin" or await session.scalar(select(User).where(User.login == login_)):
        raise HTTPException(409, "Такой логин уже занят")
    u = User(account_id=user.account_id, login=login_, name=body.name, role=body.role,
             password_hash=hash_password(body.password))
    session.add(u)
    await session.commit()
    return as_dict(u, skip=("password_hash",))


@app.delete("/api/users/{user_id}")
async def delete_user(user_id: int, user: Principal = Depends(owner), session: AsyncSession = Depends(get_session)):
    u = await session.get(User, user_id)
    if u is None or u.account_id != user.account_id:
        raise HTTPException(404, "Пользователь не найден")
    if u.id == user.user_id:
        raise HTTPException(409, "Нельзя удалить самого себя")
    await session.delete(u)
    await session.commit()
    return {"ok": True}


def _campaigns(items) -> dict:
    """Строки «кампания × товар × зона» -> {nm_id: {advert_id: кампания с зонами}}.

    Статистика у зон одной кампании общая, поэтому суммы считаются по кампаниям, а не по строкам.
    """
    out: dict = {}
    for it in items:
        camp = out.setdefault(it.nm_id, {}).setdefault(it.advert_id, {
            "advert_id": it.advert_id, "name": it.name, "status": it.status,
            "bid_type": it.bid_type, "payment_type": it.payment_type,
            "views": it.views, "clicks": it.clicks, "orders": it.orders, "spend": it.spend,
            "revenue": it.revenue, "spend_today": it.spend_today or 0.0, "placements": []})
        camp["placements"].append({"placement": it.placement, "bid": it.bid, "min_bid": it.min_bid,
                                   "zone": None if it.z_views is None else {
                                       "views": it.z_views, "clicks": it.z_clicks,
                                       "orders": it.z_orders, "spend": it.z_spend}})
    return out


def _totals(camps) -> dict:
    t = {k: sum(c[k] for c in camps) for k in ("views", "clicks", "orders", "spend", "revenue", "spend_today")}
    t["ctr"] = round(t["clicks"] / t["views"] * 100, 2) if t["views"] else None
    t["cpc"] = round(t["spend"] / t["clicks"], 2) if t["clicks"] else None
    t["drr"] = round(t["spend"] / t["revenue"] * 100, 1) if t["revenue"] else None
    return t


@app.get("/api/sellers", dependencies=[Depends(auth)])
async def sellers(session: AsyncSession = Depends(get_session)):
    out = []
    for s in (await session.scalars(select(Seller).order_by(Seller.id))).all():
        d = as_dict(s)
        by_nm = _campaigns((await session.scalars(select(Item).where(Item.seller_id == s.id))).all())
        camps = [c for cs in by_nm.values() for c in cs.values()]
        unique = {c["advert_id"]: c for c in camps}.values()
        d.update(products=len(by_nm), campaigns=len(unique),
                 active_campaigns=sum(1 for c in unique if c["status"] == 9),
                 spend=round(sum(c["spend"] for c in camps), 2),
                 spend_today=round(sum(c["spend_today"] for c in camps), 2))
        out.append(d)
    return out


@app.get("/api/sellers/{seller_id}/overview")
async def overview(seller_id: int, user: Principal = Depends(auth), session: AsyncSession = Depends(get_session)):
    """Товары магазина с кампаниями, суммами, настройками и числом ожидающих советов."""
    seller = await seller_or_404(seller_id, session)
    by_nm = _campaigns((await session.scalars(select(Item).where(Item.seller_id == seller_id))).all())
    settings_by_nm = {p.nm_id: p for p in (await session.scalars(
        select(Product).where(Product.seller_id == seller_id))).all()}
    pending: dict[int, int] = {}
    for model in (Decision, ClusterAction):
        for nm in (await session.scalars(select(model.nm_id).where(
                model.seller_id == seller_id, model.status == "proposed"))).all():
            pending[nm] = pending.get(nm, 0) + 1
    since = now() - timedelta(hours=24)
    external = set((await session.scalars(select(BidChange.nm_id).where(
        BidChange.seller_id == seller_id, BidChange.source == "external",
        BidChange.created_at >= since))).all())
    t = runner.msk_now()
    share = eng.plan_share(t.hour, t.minute)
    products_out = []
    for nm_id, camps in by_nm.items():
        p = settings_by_nm.get(nm_id)
        totals = _totals(camps.values())
        budget = p.daily_budget if p else None
        products_out.append({
            "nm_id": nm_id, "campaigns": list(camps.values()), "totals": totals,
            "pending": pending.get(nm_id, 0), "external_bids_24h": nm_id in external,
            "pace": None if not budget else {
                "budget": budget, "spent": round(totals["spend_today"], 2),
                "plan": round(budget * share, 2), "share": round(share, 3)},
            "settings": {
                "margin": p.margin if p else None, "buyout_pct": p.buyout_pct if p else 100.0,
                "stock_days": p.stock_days if p else None,
                "ai_enabled": bool(p.ai_enabled) if p else False,
                "strategy": (p.strategy if p else None) or "balance",
                "daily_budget": p.daily_budget if p else None,
                "cost_price": p.cost_price if p else None,
                "target_drr": p.target_drr if p else None,
                "breakeven_drr": p.breakeven_drr if p else None,
                "recommended_drr": p.recommended_drr if p else None}})
        if not user.is_owner:
            for f in OWNER_ONLY_PRODUCT_FIELDS:
                products_out[-1]["settings"].pop(f, None)
    products_out.sort(key=lambda x: -x["totals"]["spend"])
    all_camps = [c for cs in by_nm.values() for c in cs.values()]
    return {"seller": as_dict(seller), "products": products_out, "totals": _totals(all_camps),
            "strategies": {k: {"name": v[0], "about": v[1]} for k, v in eng.STRATEGIES.items()}}


@app.get("/api/sellers/{seller_id}/clusters", dependencies=[Depends(auth)])
async def clusters_list(seller_id: int, nm_id: int, session: AsyncSession = Depends(get_session)):
    rows = (await session.scalars(select(Cluster).where(
        Cluster.seller_id == seller_id, Cluster.nm_id == nm_id)
        .order_by(Cluster.spend.desc()).limit(500))).all()
    out = []
    for c in rows:
        d = as_dict(c)
        d["ctr"] = round(c.clicks / c.views * 100, 2) if c.views else None
        out.append(d)
    return out


@app.get("/api/sellers/{seller_id}/feed", dependencies=[Depends(auth)])
async def feed(seller_id: int, session: AsyncSession = Depends(get_session)):
    """Лента: советы и действия по ставкам и кластерам, новые сверху."""
    events = []
    for d in (await session.scalars(select(Decision).where(Decision.seller_id == seller_id)
                                    .order_by(Decision.id.desc()).limit(200))).all():
        events.append({"type": "bid", "id": d.id, "time": d.created_at, "nm_id": d.nm_id,
                       "advert_id": d.advert_id, "status": d.status, "error": d.error,
                       "title": f"Ставка {d.old_bid:g} → {d.new_bid:g} ₽ ({d.placement})",
                       "text": d.reason})
    for a in (await session.scalars(select(ClusterAction).where(ClusterAction.seller_id == seller_id)
                                    .order_by(ClusterAction.id.desc()).limit(200))).all():
        title = (f"Исключить кластер «{a.norm_query}»" if a.kind == "exclude"
                 else f"Кластер «{a.norm_query}»: ставка {a.old_bid:g} → {a.new_bid:g} ₽")
        events.append({"type": "cluster_" + a.kind, "id": a.id, "time": a.created_at,
                       "nm_id": a.nm_id, "advert_id": a.advert_id, "status": a.status,
                       "error": a.error, "title": title, "text": a.reason})
    events.sort(key=lambda e: str(e["time"]), reverse=True)
    return events[:300]


@app.post("/api/sellers", dependencies=[Depends(owner)])
async def add_seller(body: SellerIn, session: AsyncSession = Depends(get_session)):
    seller = Seller(name=body.name, token_enc=encrypt(body.token.strip()))
    session.add(seller)
    await session.commit()
    return as_dict(seller)


@app.patch("/api/sellers/{seller_id}", dependencies=[Depends(owner)])
async def patch_seller(seller_id: int, body: SellerPatch, session: AsyncSession = Depends(get_session)):
    seller = await seller_or_404(seller_id, session)
    seller.autopilot = body.autopilot
    await session.commit()
    return as_dict(seller)


@app.delete("/api/sellers/{seller_id}", dependencies=[Depends(owner)])
async def delete_seller(seller_id: int, session: AsyncSession = Depends(get_session)):
    seller = await seller_or_404(seller_id, session)
    for model in (Decision, Item, Product, Cluster, ClusterAction, SaleDay, Stock, FinanceDay, AdDay):
        for row in (await session.scalars(select(model).where(model.seller_id == seller_id))).all():
            await session.delete(row)
    for model in (runner.RuleRow, ClusterConfig):
        row = await session.get(model, seller_id)
        if row:
            await session.delete(row)
    await session.delete(seller)
    await session.commit()
    return {"ok": True}


async def _reset(session, seller):
    """Откат после сбоя шага. rollback сбрасывает загруженные объекты, и без refresh следующий шаг
    падает на seller.id (MissingGreenlet) — сбой одного шага ломал все последующие."""
    await session.rollback()
    await session.refresh(seller)


@app.post("/api/sellers/{seller_id}/refresh", dependencies=[Depends(auth)])
async def refresh(seller_id: int, session: AsyncSession = Depends(get_session)):
    """Собрать данные из кабинета и пересчитать ставки прямо сейчас."""
    seller = await seller_or_404(seller_id, session)
    async with runner.LOCK:  # не пересекаться с плановыми циклами
        try:
            rows = await runner.sync_seller(session, seller)
        except Exception as e:
            await session.rollback()
            raise HTTPException(502, f"Не удалось получить данные WB: {e}")
        result = {"rows": rows, "decisions": 0, "clusters": 0, "cluster_actions": 0,
                  "cluster_error": None, "sales_rows": 0, "sales_error": None}
        try:  # кластеры до ставок: по ним статистика делится на поиск и рекомендации
            result["clusters"] = await cluster_runner.sync_clusters(session, seller)
        except Exception as e:
            await _reset(session, seller)
            result["cluster_error"] = str(e)[:300]
        try:
            result["decisions"] = await runner.decide_seller(session, seller)
        except Exception as e:
            await session.rollback()
            raise HTTPException(502, f"Не удалось посчитать ставки: {e}")
        try:
            result["cluster_actions"] = await cluster_runner.decide_clusters(session, seller)
        except Exception as e:
            await _reset(session, seller)
            result["cluster_error"] = result["cluster_error"] or str(e)[:300]
        try:  # продажи и остатки: нужна категория «Статистика» в токене
            result["sales_rows"] = await sales_runner.sync_sales(session, seller)
        except Exception as e:
            await _reset(session, seller)
            result["sales_error"] = str(e)[:300]
        result["finance_rows"], result["finance_error"] = 0, None
        try:  # детальный отчёт о реализации: нужна категория «Финансы»
            result["finance_rows"] = await finance_runner.sync_finance(session, seller, min_interval_hours=1)
        except Exception as e:
            await _reset(session, seller)
            result["finance_error"] = str(e)[:300]
    return result


@app.get("/api/sellers/{seller_id}/bid-history", dependencies=[Depends(auth)])
async def bid_history(seller_id: int, nm_id: int, session: AsyncSession = Depends(get_session)):
    """История ставок товара по кампаниям: кто и когда менял, новые сверху."""
    rows = (await session.scalars(select(BidChange).where(
        BidChange.seller_id == seller_id, BidChange.nm_id == nm_id)
        .order_by(BidChange.id.desc()).limit(300))).all()
    return [as_dict(r) for r in rows]


@app.get("/api/sellers/{seller_id}/items", dependencies=[Depends(auth)])
async def items(seller_id: int, session: AsyncSession = Depends(get_session)):
    rows = (await session.scalars(select(Item).where(Item.seller_id == seller_id)
                                  .order_by(Item.spend.desc()))).all()
    out = []
    for it in rows:
        d = as_dict(it)
        d["ctr"] = round(it.clicks / it.views * 100, 2) if it.views else None
        d["drr"] = round(it.spend / it.revenue * 100, 1) if it.revenue else None
        out.append(d)
    return out


@app.get("/api/sellers/{seller_id}/rule", dependencies=[Depends(auth)])
async def get_rule(seller_id: int, session: AsyncSession = Depends(get_session)):
    await seller_or_404(seller_id, session)
    rule = await runner.get_rule(session, seller_id)
    await session.commit()
    return as_dict(rule)


@app.put("/api/sellers/{seller_id}/rule", dependencies=[Depends(owner)])
async def put_rule(seller_id: int, body: RuleIO, session: AsyncSession = Depends(get_session)):
    await seller_or_404(seller_id, session)
    rule = await runner.get_rule(session, seller_id)
    for key, value in body.model_dump().items():
        setattr(rule, key, value)
    await session.commit()
    return as_dict(rule)


@app.get("/api/sellers/{seller_id}/products")
async def products(seller_id: int, user: Principal = Depends(auth), session: AsyncSession = Depends(get_session)):
    hidden = () if user.is_owner else OWNER_ONLY_PRODUCT_FIELDS
    return [as_dict(p, skip=hidden) for p in (await session.scalars(
        select(Product).where(Product.seller_id == seller_id))).all()]


@app.put("/api/sellers/{seller_id}/products")
async def put_product(seller_id: int, body: ProductIO, user: Principal = Depends(auth),
                      session: AsyncSession = Depends(get_session)):
    await seller_or_404(seller_id, session)
    product = await session.scalar(select(Product).where(
        Product.seller_id == seller_id, Product.nm_id == body.nm_id))
    if product is None:
        product = Product(seller_id=seller_id, nm_id=body.nm_id)
        session.add(product)
    cost_changed = False
    if user.is_owner:  # менеджер не видит и не меняет себестоимость и цель ДРР; маржа считается сама
        cost_changed = product.cost_price != body.cost_price
        product.cost_price, product.target_drr = body.cost_price, body.target_drr
    product.buyout_pct, product.stock_days = body.buyout_pct, body.stock_days
    product.ai_enabled, product.strategy = body.ai_enabled, body.strategy
    product.daily_budget = body.daily_budget or None
    await session.commit()
    if cost_changed:
        await finance_runner.update_economics(session, seller_id)
        await session.refresh(product)
    return as_dict(product, skip=() if user.is_owner else OWNER_ONLY_PRODUCT_FIELDS)


# ---------- сводка ----------

@app.get("/api/sellers/{seller_id}/dashboard")
async def dashboard_view(seller_id: int, days: int = 7, user: Principal = Depends(auth),
                         session: AsyncSession = Depends(get_session)):
    """Главный экран: показатели по дням, сравнение с прошлым периодом, куда уходит выручка, проблемы."""
    await seller_or_404(seller_id, session)
    days = days if days in (7, 14, 30) else 7
    sales = [{"nm_id": r.nm_id, "day": r.day, "orders_qty": r.orders_qty, "orders_sum": r.orders_sum,
              "sales_qty": r.sales_qty, "sales_sum": r.sales_sum, "returns_qty": r.returns_qty}
             for r in (await session.scalars(select(SaleDay).where(SaleDay.seller_id == seller_id))).all()]
    ad_rows = (await session.scalars(select(AdDay).where(AdDay.seller_id == seller_id))).all()
    ads = [{"nm_id": a.nm_id, "day": a.day, "spend": a.spend} for a in ad_rows]
    products = (await session.scalars(select(Product).where(Product.seller_id == seller_id))).all()
    margins = {p.nm_id: p.margin for p in products} if user.is_owner else {}
    out = dashboard.build(sales, ads, margins, days, runner.msk_now().date(),
                          min((a["day"] for a in ads), default=None), min((r["day"] for r in sales), default=None))
    digest = await sales_runner.get_digest(session, seller_id)
    out["alerts"] = digest["alerts"]
    out["stock_total"] = digest["stock_total"]
    out["out_of_stock"] = sum(1 for p in digest["products"] if (p.get("stock") or 0) == 0 and (p.get("orders_qty_30") or 0) > 0)
    out["low_stock"] = sorted(
        [{"nm_id": p["nm_id"], "article": p["article"], "days_left": p["days_left"], "stock": p["stock"],
          "orders_qty_7": p["orders_qty_7"]}
         for p in digest["products"] if p.get("days_left") is not None and p["days_left"] < 14 and p.get("orders_qty_7")],
        key=lambda p: p["days_left"])[:8]
    if not user.is_owner:
        for k in ("current", "previous"):
            for r in out[k]:
                r["profit"] = None
        out["totals"]["profit"] = out["prev_totals"]["profit"] = out["delta"]["profit"] = None
        return out
    fin = await finance_runner.get_report(session, seller_id, days)
    out["structure"] = dashboard.revenue_structure(fin["totals"], fin["shop_costs"])
    out["finance_period"] = fin["period"]
    out["missing_cost"] = len(fin["missing_cost"])
    ranked = [p for p in fin["products"] if p["profit"] is not None]
    out["top_profit"] = [{k: p[k] for k in ("nm_id", "article", "profit", "revenue", "margin_pct", "net_qty")}
                         for p in sorted(ranked, key=lambda p: -p["profit"])[:5] if p["profit"] > 0]
    out["worst_profit"] = [{k: p[k] for k in ("nm_id", "article", "profit", "revenue", "margin_pct", "ads")}
                           for p in sorted(ranked, key=lambda p: p["profit"])[:5] if p["profit"] < 0]
    return out


# ---------- себестоимость и юнит-экономика (только руководитель) ----------

@app.get("/api/sellers/{seller_id}/economics", dependencies=[Depends(owner)])
async def economics_view(seller_id: int, session: AsyncSession = Depends(get_session)):
    await seller_or_404(seller_id, session)
    meta, rows = await finance_runner.economics_rows(session, seller_id)
    known = {r["nm_id"] for r in rows}
    for p in await _all_products(session, seller_id):  # товары без продаж за 30 дней — тоже в таблицу
        if p["nm_id"] not in known:
            rows.append({"nm_id": p["nm_id"], "article": p["article"], "cost_price": p["cost_price"],
                         "units": 0, "reason": "Нет продаж в финотчёте за 30 дней", "abc": None})
    return {**meta, "products": rows}


async def _all_products(session, seller_id: int) -> list[dict]:
    """Все известные товары: из финотчёта, продаж, остатков и рекламы."""
    out: dict[int, dict] = {}
    for p in (await session.scalars(select(Product).where(Product.seller_id == seller_id))).all():
        out[p.nm_id] = {"nm_id": p.nm_id, "article": None, "cost_price": p.cost_price}
    for model in (FinanceDay, SaleDay, Stock):
        for r in (await session.scalars(select(model).where(model.seller_id == seller_id))).all():
            row = out.setdefault(r.nm_id, {"nm_id": r.nm_id, "article": None, "cost_price": None})
            row["article"] = row["article"] or getattr(r, "article", None)
    out.pop(0, None)
    return sorted(out.values(), key=lambda r: (r["article"] or "", r["nm_id"]))


class CostsIn(BaseModel):
    costs: dict[int, Optional[float]] = {}  # nm_id -> себестоимость; None — стереть
    targets: dict[int, Optional[float]] = {}  # nm_id -> своя цель ДРР, %; None — от себестоимости


async def _save_costs(session, seller_id: int, values: dict[int, Optional[float]],
                      targets: Optional[dict[int, Optional[float]]] = None) -> int:
    products = {p.nm_id: p for p in (await session.scalars(
        select(Product).where(Product.seller_id == seller_id))).all()}
    for nm, cost in values.items():
        if cost is not None and (cost < 0 or cost > 10_000_000):
            raise HTTPException(422, f"Себестоимость артикула {nm}: {cost} — вне разумных пределов")
        prod = products.get(nm)
        if prod is None:
            prod = products[nm] = Product(seller_id=seller_id, nm_id=nm)
            session.add(prod)
        prod.cost_price = cost
    for nm, target in (targets or {}).items():
        if target is not None and not 0 <= target <= 100:
            raise HTTPException(422, f"Цель ДРР артикула {nm}: от 0 до 100 %")
        prod = products.get(nm)
        if prod is None:
            prod = products[nm] = Product(seller_id=seller_id, nm_id=nm)
            session.add(prod)
        prod.target_drr = target
    await session.commit()
    await finance_runner.update_economics(session, seller_id)
    return len(values)


@app.put("/api/sellers/{seller_id}/costs", dependencies=[Depends(owner)])
async def put_costs(seller_id: int, body: CostsIn, session: AsyncSession = Depends(get_session)):
    await seller_or_404(seller_id, session)
    await _save_costs(session, seller_id, body.costs, body.targets)
    return {"updated": len(set(body.costs) | set(body.targets))}


@app.get("/api/sellers/{seller_id}/costs/template", dependencies=[Depends(owner)])
async def costs_template(seller_id: int, session: AsyncSession = Depends(get_session)):
    await seller_or_404(seller_id, session)
    data = costs.template(await _all_products(session, seller_id))
    return Response(data, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": "attachment; filename*=UTF-8''sebestoimost.xlsx"})


@app.post("/api/sellers/{seller_id}/costs/import", dependencies=[Depends(owner)])
async def costs_import(seller_id: int, file: UploadFile = File(...), session: AsyncSession = Depends(get_session)):
    await seller_or_404(seller_id, session)
    name = file.filename or ""
    if not name.lower().endswith((".xlsx", ".csv")):
        raise HTTPException(422, "Нужен файл .xlsx или .csv")
    content = await file.read(5_000_001)
    if len(content) > 5_000_000:
        raise HTTPException(422, "Файл больше 5 МБ")
    by_article = {str(p["article"]).strip().lower(): p["nm_id"]
                  for p in await _all_products(session, seller_id) if p["article"]}
    try:
        result = costs.parse(content, name, by_article)
    except ValueError as e:
        raise HTTPException(422, str(e))
    except Exception:
        raise HTTPException(422, "Не удалось прочитать файл. Сохраните его как .xlsx и попробуйте снова.")
    updated = await _save_costs(session, seller_id, result["costs"]) if result["costs"] else 0
    return {"updated": updated, "skipped": result["skipped"], "errors": result["errors"]}


@app.post("/api/sellers/{seller_id}/drr-advice", dependencies=[Depends(owner)])
async def drr_advice(seller_id: int, session: AsyncSession = Depends(get_session)):
    """ИИ-менеджер предлагает цели ДРР по товарам на основе посчитанной юнит-экономики."""
    await seller_or_404(seller_id, session)
    meta, rows = await finance_runner.economics_rows(session, seller_id)
    try:
        return {"text": await advisor.drr_advice(rows, meta["profit_share"])}
    except Exception as e:
        raise HTTPException(502, str(e))


@app.get("/api/sellers/{seller_id}/decisions", dependencies=[Depends(auth)])
async def decisions(seller_id: int, session: AsyncSession = Depends(get_session)):
    rows = (await session.scalars(select(Decision).where(Decision.seller_id == seller_id)
                                  .order_by(Decision.id.desc()).limit(300))).all()
    return [as_dict(d) for d in rows]


async def _proposed(decision_id: int, session: AsyncSession) -> Decision:
    d = await session.get(Decision, decision_id)
    if d is None or d.status != "proposed":
        raise HTTPException(404, "Совет не найден или уже обработан")
    return d


@app.post("/api/decisions/{decision_id}/apply", dependencies=[Depends(auth)])
async def apply(decision_id: int, session: AsyncSession = Depends(get_session)):
    if settings.dry_run:
        raise HTTPException(409, "Включён DRY_RUN: ставки в WB не отправляются. "
                                 "Поставьте DRY_RUN=false и перезапустите сервис.")
    d = await _proposed(decision_id, session)
    seller = await seller_or_404(d.seller_id, session)
    await runner.apply_decision(session, seller, d)
    await session.commit()
    return as_dict(d)


@app.post("/api/decisions/{decision_id}/reject", dependencies=[Depends(auth)])
async def reject(decision_id: int, session: AsyncSession = Depends(get_session)):
    d = await _proposed(decision_id, session)
    d.status = "rejected"
    await session.commit()
    return as_dict(d)


@app.post("/api/sellers/{seller_id}/advice", dependencies=[Depends(auth)])
async def advice(seller_id: int, session: AsyncSession = Depends(get_session)):
    await seller_or_404(seller_id, session)
    rule = as_dict(await runner.get_rule(session, seller_id))
    its = [as_dict(i) for i in (await session.scalars(
        select(Item).where(Item.seller_id == seller_id).order_by(Item.spend.desc()))).all()]
    decs = [as_dict(d) for d in (await session.scalars(
        select(Decision).where(Decision.seller_id == seller_id, Decision.status == "proposed"))).all()]
    try:
        return {"text": await advisor.advise(its, decs, rule)}
    except Exception as e:
        raise HTTPException(502, str(e))


# ---------- кластеры запросов ----------

@app.get("/api/sellers/{seller_id}/cluster-config", dependencies=[Depends(auth)])
async def get_cluster_config(seller_id: int, session: AsyncSession = Depends(get_session)):
    await seller_or_404(seller_id, session)
    return {"config": await cluster_runner.get_config(session, seller_id), "metrics": cl.METRICS}


@app.put("/api/sellers/{seller_id}/cluster-config", dependencies=[Depends(owner)])
async def put_cluster_config(seller_id: int, body: dict, session: AsyncSession = Depends(get_session)):
    seller = await seller_or_404(seller_id, session)
    try:
        config = await cluster_runner.save_config(session, seller_id, body)
    except ValueError as e:
        raise HTTPException(422, str(e))
    await cluster_runner.decide_clusters(session, seller)
    return {"config": config}


@app.post("/api/sellers/{seller_id}/cluster-preview", dependencies=[Depends(auth)])
async def cluster_preview(seller_id: int, body: dict, session: AsyncSession = Depends(get_session)):
    """Что исключится с такими правилами. Ничего не сохраняет и не отправляет."""
    await seller_or_404(seller_id, session)
    try:
        config = cl.validate(body)
    except ValueError as e:
        raise HTTPException(422, str(e))
    actions = [a for a in await cluster_runner.build_actions(session, seller_id, config)
               if a["kind"] == "exclude"]
    await session.rollback()
    return {"count": len(actions), "spend": round(sum(a["spend"] for a in actions), 2),
            "items": actions[:200]}


@app.get("/api/sellers/{seller_id}/cluster-actions", dependencies=[Depends(auth)])
async def cluster_actions(seller_id: int, session: AsyncSession = Depends(get_session)):
    rows = (await session.scalars(select(ClusterAction).where(ClusterAction.seller_id == seller_id)
                                  .order_by(ClusterAction.status != "proposed",
                                            ClusterAction.spend.desc()).limit(300))).all()
    total = len((await session.scalars(select(Cluster.id).where(Cluster.seller_id == seller_id))).all())
    return {"clusters": total, "items": [as_dict(a) for a in rows]}


async def _proposed_action(action_id: int, session: AsyncSession) -> ClusterAction:
    a = await session.get(ClusterAction, action_id)
    if a is None or a.status != "proposed":
        raise HTTPException(404, "Совет не найден или уже обработан")
    return a


@app.post("/api/cluster-actions/{action_id}/apply", dependencies=[Depends(auth)])
async def apply_cluster_action(action_id: int, session: AsyncSession = Depends(get_session)):
    a = await _proposed_action(action_id, session)
    if a.kind != "exclude":
        raise HTTPException(409, "Ставки по кластерам пока только совет: единицы ставки в методе WB "
                                 "не сверены. Поменяйте ставку в кабинете WB вручную.")
    if settings.dry_run:
        raise HTTPException(409, "Включён DRY_RUN: изменения в WB не отправляются. "
                                 "Поставьте DRY_RUN=false и перезапустите сервис.")
    seller = await seller_or_404(a.seller_id, session)
    await cluster_runner.apply_exclusion(session, seller, a)
    await session.commit()
    return as_dict(a)


@app.post("/api/cluster-actions/{action_id}/reject", dependencies=[Depends(auth)])
async def reject_cluster_action(action_id: int, session: AsyncSession = Depends(get_session)):
    a = await _proposed_action(action_id, session)
    a.status = "rejected"
    await session.commit()
    return as_dict(a)


# ---------- продажи и виртуальный менеджер ----------

class ChatIn(BaseModel):
    messages: list[dict] = Field(min_length=1, max_length=40)


@app.get("/api/sellers/{seller_id}/sales", dependencies=[Depends(auth)])
async def sales_digest(seller_id: int, session: AsyncSession = Depends(get_session)):
    await seller_or_404(seller_id, session)
    return await sales_runner.get_digest(session, seller_id)


@app.post("/api/sellers/{seller_id}/manager")
async def manager_chat(seller_id: int, body: ChatIn, user: Principal = Depends(auth),
                       session: AsyncSession = Depends(get_session)):
    await seller_or_404(seller_id, session)
    digest = await sales_runner.get_digest(session, seller_id)
    if user.is_owner:  # руководителю менеджер отчитывается и по деньгам
        fin = await finance_runner.get_report(session, seller_id, 30)
        keep = ("nm_id", "article", "net_qty", "revenue", "for_pay", "wb_fee_pct", "commission_pct",
                "logistics", "rebill", "storage", "penalty", "ads", "cost_price", "profit", "profit_per_unit",
                "margin_pct", "abc_revenue", "abc_profit")
        digest["finance_30d"] = {"period": fin["period"], "totals": fin["totals"], "shop_costs": fin["shop_costs"],
                                 "missing_cost": fin["missing_cost"],
                                 "products": [{k: p[k] for k in keep} for p in fin["products"][:150]]}
    try:
        return {"text": await manager.reply(digest, body.messages)}
    except Exception as e:
        raise HTTPException(502, str(e))


# ---------- финансы (только руководитель) ----------

@app.get("/api/sellers/{seller_id}/finance", dependencies=[Depends(owner)])
async def finance_report(seller_id: int, days: int = 30, session: AsyncSession = Depends(get_session)):
    await seller_or_404(seller_id, session)
    return await finance_runner.get_report(session, seller_id, max(7, min(90, days)))
