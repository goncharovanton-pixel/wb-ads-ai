"""Веб-приложение: API и панель управления."""
import json
import re
import asyncio
import hmac
import time
import logging
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy import delete, func, inspect, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from . import dayspend, notify, reports
from .ad_history import snapshot_legacy_ad_days
from .cap_migration import migrate_cap_pauses
from . import advisor, backup, budget, budget_runner, cluster_runner, comms, comms_runner, costs, coverage, dashboard, factors, factors_runner, finance, finance_runner, fulfillment, llm, manager, market, memory, news_runner, pricing, runner, sales as sales_logic, sales_runner, supply, supply_requests, taxes, wb_client, wb_news
from .auth import ROLES, Principal, check_password, hash_password, login_blocked, login_failed, login_ok, make_token, read_token
from . import clusters as cl
from . import engine as eng
from .config import settings
from .crypto import decrypt, encrypt
from .db import Session as SessionMaker, engine, get_session
from .models import (Account, Invite, ActionLog, AppSetting, CapPause, TgChat, Chat, ChatMessage, Review, AdDay, AiLog, Base, MemoryNote, SupplyRequest, BidChange, BudgetRule, BudgetTopup, CommissionRate, Measurement, TariffWarehouse, WbEvent, Cluster, ClusterAction, ClusterConfig, Competitor, CostPrice, TaxRate, Decision, FinanceDay, FunnelDay, Item, RegionDay,
                     LabelLayout, Product, SaleDay, Seller, Stock, User, now, served)

from . import logs as _logs
_logs.setup()
log = logging.getLogger("app")
INDEX = Path(__file__).parent / "static" / "index.html"


async def _loop(minutes: int, job, name: str, first: float = None):
    """first — через сколько минут первый запуск (по умолчанию через период)."""
    delay = minutes if first is None else first
    while True:
        await asyncio.sleep(max(0.1, delay) * 60)
        delay = minutes
        try:
            await job()
            reports.HEARTBEAT[name] = time.time()
        except Exception:
            log.exception("%s упал", name)


def _periods() -> dict[str, int]:
    """Циклы, за которыми следит сторож (минуты)."""
    return {"плановый цикл": settings.cycle_minutes, "цикл ставок": settings.bid_cycle_minutes,
            "отзывы и чаты": settings.comms_minutes}


async def _watchdog():
    """Сообщить в Telegram, если цикл давно не проходил (сервис жив, но работа встала)."""
    from . import notify
    bad = reports.stale(_periods())
    if bad:
        await notify.send("🛑 Сервис работает, но циклы встали:\n" + "\n".join(bad))


async def _backup():
    try:
        await asyncio.to_thread(backup.run)
    except Exception:
        log.exception("резервная копия не удалась")


async def _migrate_costs():
    """Себестоимость, введённая до появления истории, становится первой записью истории."""
    from .db import Session
    async with Session() as session:
        have = {(c.seller_id, c.nm_id) for c in (await session.scalars(select(CostPrice))).all()}
        today = runner.msk_now().date().isoformat()
        for p in (await session.scalars(select(Product).where(Product.cost_price.is_not(None)))).all():
            if (p.seller_id, p.nm_id) not in have:
                session.add(CostPrice(seller_id=p.seller_id, nm_id=p.nm_id, valid_from=today, cost=p.cost_price))
        await session.commit()


def _ensure_columns(conn):
    """Мини-миграция: добавляет колонки, появившиеся после первой версии базы."""
    false = "0" if conn.dialect.name == "sqlite" else "FALSE"
    wanted = {
        "products": {"ai_enabled": f"BOOLEAN DEFAULT {false}", "margin_gross": "FLOAT",
                     "strategy": "VARCHAR(20) DEFAULT 'balance'", "daily_budget": "FLOAT",
                     "cost_price": "FLOAT", "target_drr": "FLOAT", "breakeven_drr": "FLOAT",
                     "recommended_drr": "FLOAT", "price_strategy": "VARCHAR(20) DEFAULT 'monitor'",
                     "price_offset_rub": "FLOAT", "price_offset_pct": "FLOAT", "min_margin_pct": "FLOAT", "max_price": "FLOAT", "pack_qty": "FLOAT",
                     "volume_l": "FLOAT", "volume_source": "VARCHAR(20)", "barcodes": "TEXT",
                     "vendor_code": "VARCHAR(100)", "title": "VARCHAR(300)", "photo": "VARCHAR(500)"},
        "rules": {"fbs_cost_unit": "FLOAT DEFAULT 0", "supply_cost_liter": "FLOAT DEFAULT 0", "wb_cover_days": "INTEGER DEFAULT 30"},
        "competitors": {"pack_qty": "FLOAT", "source": "VARCHAR(20) DEFAULT 'manual'"},
        "sale_days": {"buyer_sum": "FLOAT DEFAULT 0", "fbs_qty": "INTEGER DEFAULT 0", "subject": "VARCHAR(200)"},
        "stocks": {"wb_quantity": "INTEGER", "mp_quantity": "INTEGER", "balance_sum": "FLOAT", "title": "VARCHAR(300)"},
        "ad_days": {"views": "INTEGER DEFAULT 0", "clicks": "INTEGER DEFAULT 0", "orders": "INTEGER DEFAULT 0",
                    "atbs": "INTEGER DEFAULT 0", "order_sum": "FLOAT DEFAULT 0"},
        "items": {"bid_at": "DATETIME", "spend_today": "FLOAT DEFAULT 0", "spend_day": "VARCHAR(10)", "spend_at": "DATETIME", "z_views": "INTEGER", "z_clicks": "INTEGER",
                  "z_orders": "INTEGER", "z_spend": "FLOAT", "stats_partial": f"BOOLEAN DEFAULT {false}"},
        "finance_days": {"rebill": "FLOAT DEFAULT 0", "deduction_ads": "FLOAT DEFAULT 0", "deduction_loan": "FLOAT DEFAULT 0",
                         "base": "FLOAT DEFAULT 0", "commission_rub": "FLOAT DEFAULT 0"},
        "sellers": {"reviews_mode": "VARCHAR(10) DEFAULT 'draft'", "reviews_auto_min": "INTEGER DEFAULT 4",
                    "reviews_days": "INTEGER DEFAULT 30", "reply_style": "TEXT", "chat_mode": "VARCHAR(10) DEFAULT 'draft'",
                    "chat_next": "BIGINT", "daily_cap": "FLOAT", "halted": f"BOOLEAN DEFAULT {false}",
                    "currency": "VARCHAR(3)", "platform": "VARCHAR(10) DEFAULT 'wb'", "ext_id": "VARCHAR(64)",
                    "perf_enc": "TEXT", "legal_name": "VARCHAR(300)", "scopes": "TEXT", "token_exp": "DATETIME",
                    "checked_at": "DATETIME", "wb_sid": "VARCHAR(64)"},
        "bid_changes": {"user": "VARCHAR(100)"},
        "action_log": {"account_id": "INTEGER DEFAULT 1"},
        "tg_chats": {"account_id": "INTEGER DEFAULT 1"},
        "users": {"token_version": "INTEGER DEFAULT 0"},
    }
    insp = inspect(conn)
    for table, columns in wanted.items():
        have = {c["name"] for c in insp.get_columns(table)}
        for name, ddl in columns.items():
            if name not in have:
                conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}"))
    # cap_pauses: старые записи → ambiguous (остановку сервисом не доказать), дубли схлопываются с архивом, затем уникальность
    migrate_cap_pauses(conn)
    snapshot_legacy_ad_days(conn)  # старые агрегаты рекламы → снимок для истории по кампаниям


@asynccontextmanager
async def lifespan(app: FastAPI):
    if not settings.admin_token or not settings.secret_key:
        raise RuntimeError("Задайте ADMIN_TOKEN и SECRET_KEY в окружении")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.run_sync(_ensure_columns)
    await _migrate_costs()
    async with SessionMaker() as s:  # аккаунт владельца платформы: к нему относится всё, что было до фокус-группы
        if await s.get(Account, 1) is None:
            s.add(Account(id=1, name="Владелец", kind="platform", max_cabinets=100))
            await s.commit()
    if not settings.dry_run:  # очередь ответов, прерванная перезапуском, продолжается сама
        async with SessionMaker() as s:
            for sid in set((await s.scalars(select(Review.seller_id).where(Review.status == "queued"))).all()):
                _start_queue(sid)
    tasks = [asyncio.create_task(_loop(settings.cycle_minutes, runner.run_all, "плановый цикл")),
             asyncio.create_task(_loop(settings.bid_cycle_minutes, runner.pace_all, "цикл ставок")),
             asyncio.create_task(_loop(24 * 60, _backup, "резервная копия")),
             # новости, уведомления, тарифы, комиссии, замеры WB: раз в час, первый раз через 2 минуты после запуска
             asyncio.create_task(_loop(60, news_runner.run_all, "изменения WB", first=2)),
             asyncio.create_task(_loop(60, _daily_briefs, "советы на сводке", first=20)),
             asyncio.create_task(_loop(settings.comms_minutes, comms_runner.run_all, "отзывы и чаты")),
             asyncio.create_task(_loop(1, notify.poll, "telegram", first=0.2)),
             asyncio.create_task(_loop(15, reports.daily, "ежедневный отчёт", first=1)),
             asyncio.create_task(_loop(15, _watchdog, "сторож циклов"))]
    await _backup()  # копия при каждом запуске: перед обновлением версии она особенно нужна
    yield
    for t in tasks:
        t.cancel()


# /docs, /redoc и /openapi.json наружу не отдаём: полный перечень методов сервиса посторонним не нужен
app = FastAPI(title="WB Ads AI", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


bearer = HTTPBearer(auto_error=False)


# объект в пути запроса -> модель, по которой видно, чей это кабинет
_OWNED = (("/api/reviews/", "rid", "Review"), ("/api/chats/", "cid", "Chat"),
          ("/api/supply-requests/", "rid", "SupplyRequest"), ("/api/decisions/", "decision_id", "Decision"),
          ("/api/cluster-actions/", "action_id", "ClusterAction"))


async def _tenant_guard(request: Request, p: Principal, session) -> None:
    """Изоляция клиентов: кабинет (или объект кабинета) из пути запроса должен принадлежать аккаунту
    пользователя. Чужой — 404, как будто его нет. Одна проверка на все эндпоинты: новые защищены сами."""
    from . import models as M
    seller_id = request.path_params.get("seller_id")
    if seller_id is None:
        for prefix, param, model in _OWNED:
            if request.url.path.startswith(prefix) and param in request.path_params:
                try:
                    obj = await session.get(getattr(M, model), int(request.path_params[param]))
                except ValueError:
                    obj = None
                seller_id = obj.seller_id if obj is not None else None
                break
    if seller_id is None:
        return
    try:
        seller = await session.get(Seller, int(seller_id))
    except ValueError:
        seller = None
    if seller is not None and (seller.account_id or 1) != p.account_id:
        raise HTTPException(404, "Не найдено")


async def auth(request: Request, creds: HTTPAuthorizationCredentials = Depends(bearer),
               session: AsyncSession = Depends(get_session)) -> Principal:
    """Кто делает запрос. Токен выдаёт /api/login."""
    p = read_token(creds.credentials) if creds else None
    if p is None:
        raise HTTPException(401, "Войдите заново")
    if p.account_id != 1:
        acc = await session.get(Account, p.account_id)
        if acc is None or not acc.active:
            raise HTTPException(401, "Доступ закрыт")
    if p.user_id is not None:  # пользователя могли удалить или сменить ему роль
        user = await session.get(User, p.user_id)
        if user is None:
            raise HTTPException(401, "Пользователь удалён")
        if (user.token_version or 0) != p.version:
            raise HTTPException(401, "Сессия завершена — войдите заново")
        p.role = user.role
    elif p.version != await _admin_version(session):
        raise HTTPException(401, "Сессия завершена — войдите заново")
    await _tenant_guard(request, p, session)
    return p


def is_platform(p: Principal) -> bool:
    """Владелец платформы: руководитель аккаунта 1 (приглашения, фокус-группа, Telegram-бот)."""
    return p.is_owner and p.account_id == 1


async def platform(user: Principal = Depends(auth)) -> Principal:
    if not is_platform(user):
        raise HTTPException(403, "Доступно только владельцу сервиса")
    return user


async def _admin_version(session) -> int:
    row = await session.get(AppSetting, "admin_version")
    return int(row.value) if row and row.value else 0


async def audit(session, user, action: str, details: str = "", seller_id: Optional[int] = None):
    """Журнал действий людей: кто, что, где. Пишется в той же транзакции, что и само действие."""
    who = user.login if hasattr(user, "login") else str(user)
    session.add(ActionLog(account_id=getattr(user, "account_id", 1), seller_id=seller_id, user=who, action=action,
                          details=(details or "")[:2000]))


async def owner(user: Principal = Depends(auth)) -> Principal:
    if not user.is_owner:
        raise HTTPException(403, "Доступно только руководителю")
    return user


OWNER_ONLY_PRODUCT_FIELDS = ("margin", "margin_gross", "min_margin_pct", "cost_price", "breakeven_drr", "recommended_drr")


SECRET_COLUMNS = ("token_enc", "perf_enc")  # зашифрованные ключи никогда не уходят в ответ API


def as_dict(obj, skip=()) -> dict:
    skip = set(skip) | set(SECRET_COLUMNS)
    return {c.name: getattr(obj, c.name) for c in obj.__table__.columns if c.name not in skip}


# поля кабинета, которые видит панель: явный список, новые колонки сами в ответ не попадают
SELLER_FIELDS = ("id", "name", "platform", "legal_name", "currency", "autopilot", "halted", "reviews_mode", "reviews_auto_min",
                 "reviews_days", "reply_style", "chat_mode", "last_sync", "last_error", "created_at", "checked_at")
SELLER_OWNER_FIELDS = ("account_id", "daily_cap", "token_exp", "ext_id")


def seller_out(seller: Seller, user) -> dict:
    keys = SELLER_FIELDS + (SELLER_OWNER_FIELDS if user.is_owner else ())
    return {k: getattr(seller, k) for k in keys}


def wb_only(seller: Seller) -> Seller:
    """Команда работает только с WB: ключ Ozon не должен уйти на серверы WB (и наоборот)."""
    if seller.platform != "wb":
        raise HTTPException(409, "Эта команда — для кабинетов Wildberries. Для Ozon она пока не поддерживается.")
    return seller


async def seller_or_404(seller_id: int, session: AsyncSession) -> Seller:
    seller = await session.get(Seller, seller_id)
    if seller is None:
        raise HTTPException(404, "Кабинет не найден")
    return seller


class SellerIn(BaseModel):
    name: str = Field(default="", max_length=200)  # пусто — название возьмём из WB
    token: str = Field(min_length=20)


class SellerPatch(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=200)
    autopilot: Optional[bool] = None  # управление рекламой отдано сервису
    reviews_mode: Optional[str] = Field(default=None, pattern="^(off|draft|auto)$")
    reviews_auto_min: Optional[int] = Field(default=None, ge=1, le=5)
    reviews_days: Optional[int] = Field(default=None, ge=1, le=365)
    reply_style: Optional[str] = Field(default=None, max_length=2000)
    chat_mode: Optional[str] = Field(default=None, pattern="^(off|draft|auto)$")
    daily_cap: Optional[float] = Field(default=None, ge=0, le=10_000_000)  # 0 — снять потолок


class RuleIO(BaseModel):
    mode: str = Field(pattern="^(drr|profit)$")
    target_drr: float = Field(gt=0, le=100)
    profit_share: float = Field(gt=0, le=100)
    max_cpm: float = Field(gt=0, le=5000)  # ₽ за 1000 показов: выше — почти наверняка опечатка
    max_cpc: float = Field(gt=0, le=500)  # ₽ за клик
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
    cost_from: Optional[date] = None  # с какого дня действует новая себестоимость; пусто — сегодня
    target_drr: Optional[float] = Field(default=None, ge=0, le=100)  # своя цель ДРР; пусто — от себестоимости


@app.get("/")
async def index():
    return FileResponse(INDEX)


@app.get("/compare")
async def compare_page():
    return FileResponse(INDEX.parent / "compare.html", headers={"Cache-Control": "no-cache"})


@app.get("/labels")
async def labels_page():
    return FileResponse(INDEX.parent / "labels.html", headers={"Cache-Control": "no-cache"})


@app.get("/labels/scan")
async def scan_page():
    return FileResponse(INDEX.parent / "scan.html", headers={"Cache-Control": "no-cache"})


# Сборщики для обучения моделей — отказ от всего сайта. Поиск, превью ссылок и запросы по просьбе человека сюда
# намеренно не входят. robots.txt — просьба, а не защита: закрытое защищает проверка входа.
AI_TRAINING_BOTS = ("GPTBot", "ClaudeBot", "Google-Extended", "Applebot-Extended", "meta-externalagent", "CCBot")
ROBOTS = "".join(f"User-agent: {bot}\n" for bot in AI_TRAINING_BOTS) + "Disallow: /\n\nUser-agent: *\nDisallow: /api/\n"


@app.get("/robots.txt")
async def robots():
    return Response(ROBOTS, media_type="text/plain; charset=utf-8")


@app.get("/terms")
async def terms_page():
    return FileResponse(INDEX.parent / "terms.html", headers={"Cache-Control": "no-cache"})


STATIC = {"cabinet.css": "text/css", "cabinet.js": "text/javascript", "labels.js": "text/javascript",
          "scan.js": "text/javascript"}  # явный список: из папки отдаём только эти файлы


@app.get("/static/{name}")
async def static_file(name: str):
    if name not in STATIC:
        raise HTTPException(404, "Не найдено")
    return FileResponse(INDEX.parent / name, media_type=STATIC[name], headers={"Cache-Control": "no-cache"})


class LoginIn(BaseModel):
    login: str = Field(min_length=1, max_length=100)
    password: str = Field(min_length=1, max_length=200)


@app.post("/api/login")
async def login(body: LoginIn, request: Request, session: AsyncSession = Depends(get_session)):
    name = body.login.strip().lower()
    ip = (request.headers.get("x-forwarded-for") or (request.client.host if request.client else "")).split(",")[0].strip()
    keys = ("ip:" + ip, "login:" + name)
    left = login_blocked(*keys)
    if left:
        raise HTTPException(429, f"Слишком много неудачных попыток входа. Попробуйте через {left // 60 + 1} мин.")
    if name == "admin" and hmac.compare_digest(body.password.encode(), settings.admin_token.encode()):
        p = Principal(None, "admin", "owner", 1, await _admin_version(session))
    else:
        user = await session.scalar(select(User).where(User.login == name))
        if user is None or not check_password(body.password, user.password_hash):
            login_failed(*keys)
            if login_blocked(*keys):
                from . import notify
                await notify.send(f"🔐 Подбор пароля к панели: 5 неудачных входов (логин «{name}», адрес {ip}). Вход с этого адреса закрыт на 15 минут.")
            raise HTTPException(401, "Неверный логин или пароль")
        acc = await session.get(Account, user.account_id) if user.account_id != 1 else None
        if acc is not None and not acc.active:
            raise HTTPException(403, "Доступ закрыт владельцем сервиса")
        p = Principal(user.id, user.login, user.role, user.account_id, user.token_version or 0)
    login_ok(*keys)
    return {"token": make_token(p), "login": p.login, "role": p.role}


@app.post("/api/logout-all")
async def logout_all(user: Principal = Depends(owner), session: AsyncSession = Depends(get_session)):
    """Завершить все сессии пользователей своего аккаунта (в том числе свою): например, если потерян телефон."""
    for u in (await session.scalars(select(User).where(User.account_id == user.account_id))).all():
        u.token_version = (u.token_version or 0) + 1
    if user.account_id == 1:  # аварийный вход admin — только у владельца платформы
        row = await session.get(AppSetting, "admin_version")
        v = str(await _admin_version(session) + 1)
        if row is None:
            session.add(AppSetting(key="admin_version", value=v))
        else:
            row.value = v
    await audit(session, user, "Завершены все сессии")
    await session.commit()
    return {"ok": True}


@app.get("/api/state")
async def state(user: Principal = Depends(auth)):
    return {"dry_run": settings.dry_run, "cycle_minutes": settings.cycle_minutes,
            "bid_cycle_minutes": settings.bid_cycle_minutes,
            "ai": bool(settings.llm_api_key), "ai_model": memory.model_name(), "login": user.login, "role": user.role,
            "role_name": ROLES[user.role], "platform": is_platform(user), "tester": user.account_id != 1}


# ---------- фокус-группа: приглашения и аккаунты (только владелец платформы) ----------

class InviteIn(BaseModel):
    note: str = Field(default="", max_length=300)
    days: int = Field(default=14, ge=1, le=90)


def _invite_out(i: Invite) -> dict:
    t = datetime.now(timezone.utc)
    exp = i.expires_at if i.expires_at.tzinfo else i.expires_at.replace(tzinfo=timezone.utc)
    state = "revoked" if i.revoked else "used" if i.used_at else "expired" if exp < t else "active"
    return {"code": i.code, "note": i.note, "created_at": i.created_at, "expires_at": i.expires_at,
            "used_at": i.used_at, "account_id": i.account_id, "state": state}


@app.get("/api/invites")
async def invites(user: Principal = Depends(platform), session: AsyncSession = Depends(get_session)):
    return [_invite_out(i) for i in (await session.scalars(select(Invite).order_by(Invite.created_at.desc()))).all()]


@app.post("/api/invites")
async def create_invite(body: InviteIn, user: Principal = Depends(platform), session: AsyncSession = Depends(get_session)):
    import secrets
    i = Invite(code=secrets.token_urlsafe(18), note=body.note.strip(), created_by=user.login,
               expires_at=datetime.now(timezone.utc) + timedelta(days=body.days))
    session.add(i)
    await audit(session, user, "Приглашение создано", f"{i.note or 'без пометки'}, на {body.days} дн.")
    await session.commit()
    return _invite_out(i)


@app.delete("/api/invites/{code}")
async def revoke_invite(code: str, user: Principal = Depends(platform), session: AsyncSession = Depends(get_session)):
    i = await session.get(Invite, code)
    if i is None:
        raise HTTPException(404, "Приглашение не найдено")
    i.revoked = True
    await audit(session, user, "Приглашение отозвано", i.note)
    await session.commit()
    return _invite_out(i)


@app.get("/api/accounts")
async def accounts(user: Principal = Depends(platform), session: AsyncSession = Depends(get_session)):
    """Участники фокус-группы: кабинеты, пользователи, когда подключились и последнее обновление данных."""
    out = []
    for a in (await session.scalars(select(Account).order_by(Account.id))).all():
        sellers = (await session.scalars(select(Seller).where(Seller.account_id == a.id))).all()
        users_ = (await session.scalars(select(User).where(User.account_id == a.id))).all()
        out.append({"id": a.id, "name": a.name, "kind": a.kind, "active": a.active, "max_cabinets": a.max_cabinets,
                    "created_at": a.created_at, "users": [u.login for u in users_],
                    "cabinets": [{"name": x.name, "last_sync": x.last_sync, "last_error": x.last_error,
                                  "autopilot": x.autopilot} for x in sellers]})
    return out


class AccountPatch(BaseModel):
    active: Optional[bool] = None
    max_cabinets: Optional[int] = Field(default=None, ge=0, le=50)


@app.patch("/api/accounts/{account_id}")
async def patch_account(account_id: int, body: AccountPatch, user: Principal = Depends(platform),
                        session: AsyncSession = Depends(get_session)):
    a = await session.get(Account, account_id)
    if a is None or a.kind == "platform":
        raise HTTPException(404, "Аккаунт не найден")
    if body.active is not None:
        a.active = body.active
        # отключённый аккаунт: сервис перестаёт что-либо делать в WB по его кабинетам
        for x in (await session.scalars(select(Seller).where(Seller.account_id == account_id))).all():
            x.halted = not body.active or x.halted
    if body.max_cabinets is not None:
        a.max_cabinets = body.max_cabinets
    await audit(session, user, "Аккаунт фокус-группы изменён", f"{a.name}: " + ", ".join(f"{k}={v}" for k, v in body.model_dump(exclude_none=True).items()))
    await session.commit()
    return {"ok": True}


class JoinIn(BaseModel):
    code: str = Field(min_length=10, max_length=64)
    company: str = Field(min_length=1, max_length=200)
    name: str = Field(default="", max_length=200)
    login: str = Field(min_length=3, max_length=100, pattern=r"^[A-Za-z0-9._-]+$")
    password: str = Field(min_length=8, max_length=200)


async def _valid_invite(session, code: str) -> Invite:
    i = await session.get(Invite, code)
    exp = (i.expires_at if i.expires_at.tzinfo else i.expires_at.replace(tzinfo=timezone.utc)) if i else None
    if i is None or i.revoked or i.used_at or exp < datetime.now(timezone.utc):
        raise HTTPException(404, "Приглашение недействительно: оно уже использовано, отозвано или истекло. Попросите новое.")
    return i


@app.get("/api/join/{code}")
async def join_check(code: str, request: Request, session: AsyncSession = Depends(get_session)):
    ip = (request.headers.get("x-forwarded-for") or (request.client.host if request.client else "")).split(",")[0].strip()
    if login_blocked("join:" + ip):
        raise HTTPException(429, "Слишком много попыток. Попробуйте позже.")
    try:
        i = await _valid_invite(session, code)
    except HTTPException:
        login_failed("join:" + ip)
        raise
    return {"ok": True, "note": i.note}


@app.post("/api/join")
async def join(body: JoinIn, request: Request, session: AsyncSession = Depends(get_session)):
    """Регистрация по приглашению: новый аккаунт (своё пространство) и его руководитель. Сразу выдаём вход."""
    ip = (request.headers.get("x-forwarded-for") or (request.client.host if request.client else "")).split(",")[0].strip()
    if login_blocked("join:" + ip):
        raise HTTPException(429, "Слишком много попыток. Попробуйте позже.")
    try:
        i = await _valid_invite(session, body.code)
    except HTTPException:
        login_failed("join:" + ip)
        raise
    login_ = body.login.lower()
    if login_ == "admin" or await session.scalar(select(User).where(User.login == login_)):
        raise HTTPException(409, "Такой логин уже занят — придумайте другой")
    acc = Account(name=body.company.strip(), kind="tester", invite=i.code)
    session.add(acc)
    await session.flush()
    u = User(account_id=acc.id, login=login_, name=body.name.strip(), role="owner", password_hash=hash_password(body.password))
    session.add(u)
    i.used_at, i.account_id = datetime.now(timezone.utc), acc.id
    await session.flush()
    session.add(ActionLog(account_id=1, user=login_, action="Новый участник фокус-группы", details=f"{acc.name} ({i.note})"))
    session.add(ActionLog(account_id=acc.id, user=login_, action="Аккаунт создан по приглашению", details=acc.name))
    await session.commit()
    from . import notify
    await notify.send(f"👋 Новый участник фокус-группы: {acc.name}, логин {login_} (приглашение: {i.note or 'без пометки'})", dedup=False)
    p = Principal(u.id, u.login, u.role, acc.id, 0)
    return {"token": make_token(p), "login": p.login, "role": p.role}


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
    await audit(session, user, "Пользователь добавлен", f"{login_} ({ROLES[body.role]})")
    await session.commit()
    return as_dict(u, skip=("password_hash",))


@app.delete("/api/users/{user_id}")
async def delete_user(user_id: int, user: Principal = Depends(owner), session: AsyncSession = Depends(get_session)):
    u = await session.get(User, user_id)
    if u is None or u.account_id != user.account_id:
        raise HTTPException(404, "Пользователь не найден")
    if u.id == user.user_id:
        raise HTTPException(409, "Нельзя удалить самого себя")
    await audit(session, user, "Пользователь удалён", u.login)
    # история ИИ привязана к логину: новый пользователь с тем же логином не должен получить чужие разговоры
    await session.execute(update(AiLog).where(AiLog.user == u.login).values(user=f"{u.login} (удалён, №{u.id})"[:100]))
    await session.execute(delete(LabelLayout).where(LabelLayout.account_id == u.account_id, LabelLayout.user_id == u.id))
    await session.delete(u)
    await session.commit()
    return {"ok": True}


def _campaigns(items) -> dict:
    """Строки «кампания × товар × зона» -> {nm_id: {advert_id: кампания с зонами}}.

    Статистика у зон одной кампании общая, поэтому суммы считаются по кампаниям, а не по строкам.
    """
    out: dict = {}
    today = runner.msk_now().date().isoformat()
    for it in items:
        camp = out.setdefault(it.nm_id, {}).setdefault(it.advert_id, {
            "advert_id": it.advert_id, "name": it.name, "status": it.status,
            "bid_type": it.bid_type, "payment_type": it.payment_type,
            "views": it.views, "clicks": it.clicks, "orders": it.orders, "spend": it.spend,
            "revenue": it.revenue, "placements": [], "partial": False,
            # вчерашнее и неприсланное — неизвестно, а не ноль
            "spend_today": it.spend_today if it.spend_day == today else None})
        camp["partial"] = camp["partial"] or bool(it.stats_partial) or dayspend.unconfirmed(it, today)
        camp["placements"].append({"placement": it.placement, "bid": it.bid, "min_bid": it.min_bid,
                                   "zone": None if it.z_views is None else {
                                       "views": it.z_views, "clicks": it.z_clicks,
                                       "orders": it.z_orders, "spend": it.z_spend}})
    return out


def _item_row(it) -> dict:
    """Строка кампании наружу (API и ИИ): вчерашний расход не выдаётся за сегодняшний, неподтверждённый помечен."""
    today = runner.msk_now().date().isoformat()
    d = as_dict(it)
    if it.spend_day != today:
        d["spend_today"] = None
    d["spend_today_partial"] = bool(it.stats_partial) or dayspend.unconfirmed(it, today)
    return d


def _spend_today(camps) -> tuple:
    """(известная часть расхода за сегодня или None, есть ли неподтверждённое). Завершённые сегодня не тратят."""
    live = [c for c in camps if c["status"] in dayspend.LIVE_STATUSES or c["spend_today"] is not None]
    known = [c["spend_today"] for c in live if c["spend_today"] is not None]
    partial = len(known) < len(live) or any(c["partial"] for c in live)
    return (None if live and not known else round(sum(known), 2)), partial


def _totals(camps) -> dict:
    camps = list(camps)
    t = {k: sum(c[k] for c in camps) for k in ("views", "clicks", "orders", "spend", "revenue")}
    t["spend_today"], t["spend_today_partial"] = _spend_today(camps)
    t["ctr"] = round(t["clicks"] / t["views"] * 100, 2) if t["views"] else None
    t["cpc"] = round(t["spend"] / t["clicks"], 2) if t["clicks"] else None
    t["drr"] = round(t["spend"] / t["revenue"] * 100, 1) if t["revenue"] else None
    return t


@app.get("/api/sellers")
async def sellers(user: Principal = Depends(auth), session: AsyncSession = Depends(get_session)):
    out = []
    for s in (await session.scalars(select(Seller).where(Seller.account_id == user.account_id).order_by(Seller.id))).all():
        d = seller_out(s, user)
        by_nm = _campaigns((await session.scalars(select(Item).where(Item.seller_id == s.id))).all())
        camps = [c for cs in by_nm.values() for c in cs.values()]
        unique = {c["advert_id"]: c for c in camps}.values()
        since7 = (runner.msk_now().date() - timedelta(days=6)).isoformat()
        q7, s7 = (await session.execute(select(func.sum(SaleDay.orders_qty), func.sum(SaleDay.orders_sum)).where(
            SaleDay.seller_id == s.id, SaleDay.day >= since7))).one()
        sales_days, _ = await coverage.known_days(session, s.id, "sales", since7, runner.msk_now().date().isoformat())
        if q7 is None and not sales_days:  # заказы за неделю не загружались: это не ноль
            d.update(orders_qty_7=None, orders_sum_7=None)
        else:
            d.update(orders_qty_7=q7 or 0, orders_sum_7=round(s7 or 0, 2))
        d.update(products=len(by_nm), campaigns=len(unique),
                 active_campaigns=sum(1 for c in unique if c["status"] == 9),
                 spend=round(sum(c["spend"] for c in camps), 2),
                 spend_today=_spend_today(camps)[0],
                 spend_today_partial=_spend_today(camps)[1])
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
    articles = {s.nm_id: s.article for s in (await session.scalars(select(Stock).where(Stock.seller_id == seller_id))).all() if s.article}
    for nm_id, camps in by_nm.items():
        p = settings_by_nm.get(nm_id)
        totals = _totals(camps.values())
        budget = p.daily_budget if p else None
        products_out.append({
            "nm_id": nm_id, "campaigns": list(camps.values()), "totals": totals,
            "article": (p.vendor_code if p else None) or articles.get(nm_id), "title": p.title if p else None,
            "photo": p.photo if p else None,
            "pending": pending.get(nm_id, 0), "external_bids_24h": nm_id in external,
            "pace": None if not budget else {
                "budget": budget, "spent": totals["spend_today"], "partial": totals["spend_today_partial"],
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
    return {"seller": seller_out(seller, user), "products": products_out, "totals": _totals(all_camps),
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


@app.post("/api/sellers")
async def add_seller(body: SellerIn, user: Principal = Depends(owner), session: AsyncSession = Depends(get_session)):
    """Новый кабинет WB: проверяем токен (обязательные категории), не даём добавить тот же кабинет дважды,
    сохраняем и сразу в фоне собираем данные."""
    tok = body.token.strip()
    mine = 0
    for s in (await session.scalars(select(Seller))).all():
        mine += (s.account_id or 1) == user.account_id
        try:
            same = decrypt(s.token_enc) == tok
        except Exception:
            same = False
        if same:  # чужое имя кабинета не раскрываем
            raise HTTPException(409, f"Этот токен уже подключён: кабинет «{s.name}»" if (s.account_id or 1) == user.account_id
                                else "Этот кабинет WB уже подключён к сервису другим пользователем")
    acc = await session.get(Account, user.account_id)
    if acc is not None and acc.kind != "platform" and mine >= (acc.max_cabinets or 3):
        raise HTTPException(409, f"В тестовом доступе — до {acc.max_cabinets} кабинетов. Напишите владельцу сервиса, если нужно больше.")
    res = await wb_client.check_scopes(tok)
    if all(v is False for v in res.values()):
        raise HTTPException(422, "WB не принял токен ни для одной категории — проверьте, что скопирован весь токен")
    missing = [wb_client.SCOPES[k][0] for k, v in res.items() if wb_client.SCOPES[k][3] and v is False]
    if missing:
        raise HTTPException(422, "В токене нет обязательных категорий: " + ", ".join(missing) + ". Кабинет не добавлен.")
    seller = Seller(name=body.name.strip() or "Кабинет WB", token_enc=encrypt(tok), account_id=user.account_id)
    await refresh_connection(seller, tok, res)
    if not body.name.strip() and seller.legal_name:  # название не задали — берём из WB
        seller.name = seller.legal_name.split(" · ")[0][:200]
    session.add(seller)
    await session.flush()
    await audit(session, user, "Кабинет добавлен", seller.name, seller.id)
    await session.commit()
    _first_sync(seller.id)
    return {**seller_out(seller, user), "scopes": _scopes_out(res), "connection": _connection_out(seller)}


def _first_sync(sid: int) -> None:
    """Первая загрузка нового кабинета в фоне: ответ на подключение её не ждёт."""
    async def run():
        try:
            await runner.run_seller(sid)
        except Exception:
            log.exception("первая загрузка кабинета %s", sid)
    _bulk_tasks[-sid] = asyncio.create_task(run())


class OzonIn(BaseModel):
    name: str = Field(default="", max_length=200)  # пусто — название возьмём из Ozon
    client_id: str = Field(min_length=1, max_length=64, pattern=r"^\d+$")
    api_key: str = Field(min_length=10, max_length=200)
    perf_client_id: str = Field(default="", max_length=200)
    perf_secret: str = Field(default="", max_length=300)


def _perf_taken(other: Seller, user: Principal) -> str:
    """Почему этот аккаунт рекламы нельзя подключить. Название чужого кабинета не раскрываем."""
    if (other.account_id or 1) == user.account_id:
        return f"Этот аккаунт рекламы уже подключён к вашему кабинету «{other.name}»."
    return "Этот аккаунт рекламы уже подключён к сервису другим пользователем."


@app.post("/api/sellers/ozon")
async def add_ozon(body: OzonIn, user: Principal = Depends(owner), session: AsyncSession = Depends(get_session)):
    """Новый кабинет Ozon: проверяем ключ Seller API (и Performance, если указан), сохраняем зашифрованными."""
    import json as _json
    from . import ozon_client, ozon_runner
    mine = 0
    for x in (await session.scalars(select(Seller))).all():
        mine += (x.account_id or 1) == user.account_id
        if x.platform == "ozon" and x.ext_id == body.client_id.strip():
            raise HTTPException(409, f"Этот кабинет Ozon уже подключён: «{x.name}»" if (x.account_id or 1) == user.account_id
                                else "Этот кабинет Ozon уже подключён к сервису другим пользователем")
    acc = await session.get(Account, user.account_id)
    if acc is not None and acc.kind != "platform" and mine >= (acc.max_cabinets or 3):
        raise HTTPException(409, f"В тестовом доступе — до {acc.max_cabinets} кабинетов.")
    if bool(body.perf_client_id.strip()) != bool(body.perf_secret.strip()):
        raise HTTPException(422, "Для рекламы Ozon нужны оба значения: Client ID и Client Secret. Или оставьте оба поля пустыми — рекламу можно подключить позже.")
    try:
        info = await ozon_client.SellerAPI(body.client_id, body.api_key).check()
    except ozon_client.OzonNetworkError:
        raise HTTPException(502, "Ozon не ответил или прислал непонятный ответ. Магазин не добавлен, повторите через минуту.")
    except ozon_client.OzonError as e:
        raise HTTPException(422, f"Ozon не принял Client-Id и API-ключ Seller API: {e}")
    perf, perf_error = None, None
    if body.perf_client_id.strip() or body.perf_secret.strip():
        try:
            perf = await ozon_client.PerfAPI(body.perf_client_id, body.perf_secret).check()
        except ozon_client.OzonNetworkError:
            perf_error = "Ozon не ответил на проверку ключа рекламы или прислал непонятный ответ. Магазин добавлен, рекламу можно подключить позже в его настройках."
        except ozon_client.OzonError:  # реклама необязательна: из-за её ключа продажи не блокируем
            perf_error = "Ключ рекламы Ozon не принят. Магазин добавлен, рекламу можно подключить позже в его настройках."
    seller = Seller(name=body.name.strip() or "Магазин Ozon", platform="ozon", ext_id=body.client_id.strip(),
                    token_enc=encrypt(body.api_key.strip()), account_id=user.account_id,
                    perf_enc=encrypt(_json.dumps({"client_id": body.perf_client_id.strip(), "client_secret": body.perf_secret.strip()}))
                    if perf is not None else None)
    await refresh_connection(seller)
    if not body.name.strip() and seller.legal_name:
        seller.name = seller.legal_name[:200]
    async with ozon_runner.PERF_LOCK:
        other = await ozon_runner.perf_owner(session, body.perf_client_id) if seller.perf_enc else None
        if other is not None:  # чужой или второй магазин: продажи подключаем, рекламу — нет
            seller.perf_enc, perf = None, None
            seller.scopes = _json.dumps({**_json.loads(seller.scopes), "performance": "none"})
            perf_error = _perf_taken(other, user) + " Магазин добавлен без рекламы."
        session.add(seller)
        await session.flush()
        await audit(session, user, "Кабинет Ozon добавлен", seller.name, seller.id)
        await session.commit()
    _first_sync(seller.id)
    return {**seller_out(seller, user), "check": {"seller": info, "performance": perf, "performance_error": perf_error}, "connection": _connection_out(seller)}


@app.patch("/api/sellers/{seller_id}")
async def patch_seller(seller_id: int, body: SellerPatch, user: Principal = Depends(owner),
                       session: AsyncSession = Depends(get_session)):
    seller = await seller_or_404(seller_id, session)
    changed = []
    for k, v in body.model_dump(exclude_none=True).items():
        if k == "daily_cap":
            v = v or None
        if getattr(seller, k) != v:
            changed.append(f"{k}: {getattr(seller, k) if k != 'reply_style' else '…'} → {v if k != 'reply_style' else '…'}")
        setattr(seller, k, v)
    if changed:
        await audit(session, user, "Настройки кабинета", "; ".join(changed), seller_id)
    await session.commit()
    return seller_out(seller, user)


class HaltIn(BaseModel):
    on: bool


# ---------- реклама: создать кампанию, добавить/убрать товары (только руководитель: это деньги) ----------

class CampaignIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    nm_ids: list[int] = Field(min_length=1, max_length=50)
    bid_type: str = Field(default="manual", pattern="^(manual|unified)$")
    payment_type: str = Field(default="cpm", pattern="^(cpm|cpc)$")
    placements: list[str] = Field(default_factory=lambda: ["search"])
    budget: int = Field(default=0, ge=0, le=1_000_000)  # 0 — не пополнять; иначе от 1000 ₽ (минимум WB)
    source: int = Field(default=1)
    start: bool = False


async def _ads_writable(session, seller_id: int) -> Seller:
    seller = wb_only(await seller_or_404(seller_id, session))
    if settings.dry_run:
        raise HTTPException(409, "Режим советов: сервис ничего не меняет в WB. Создайте кампанию в кабинете WB или снимите режим советов.")
    if seller.halted:
        raise HTTPException(409, "Включён стоп-кран: сервис ничего не отправляет в WB по этому кабинету")
    return seller


def _resync_soon(sid: int, delay: float = 70.0):
    """Новая кампания и состав товаров видны после загрузки списка кампаний; у WB он под жёстким лимитом —
    берём его не сразу, а через минуту, одним запросом."""
    async def go():
        await asyncio.sleep(delay)
        try:
            await runner.run_seller(sid)
        except Exception:
            log.exception("обновление после изменения кампании, кабинет %s", sid)
    _bulk_tasks[-sid] = asyncio.create_task(go())


def _wb_fail(e: Exception, what: str) -> HTTPException:
    if isinstance(e, wb_client.WBNetworkError):
        return HTTPException(502, f"{what}: WB не ответил, исход неизвестен. Проверьте в кабинете WB, прежде чем повторять.")
    return HTTPException(502, f"{what}: {e}")


@app.post("/api/sellers/{seller_id}/campaigns")
async def create_campaign(seller_id: int, body: CampaignIn, user: Principal = Depends(owner),
                          session: AsyncSession = Depends(get_session)):
    """Создать кампанию WB с товарами; по желанию сразу пополнить бюджет и запустить."""
    seller = await _ads_writable(session, seller_id)
    placements = [p for p in body.placements if p in ("search", "recommendations")] or ["search"]
    if body.budget and body.budget < 1000:
        raise HTTPException(422, "Минимальное пополнение бюджета WB — 1000 ₽")
    if body.source not in budget.SOURCES:
        raise HTTPException(422, "Неизвестный источник оплаты")
    if body.start and not body.budget:
        raise HTTPException(422, "Чтобы запустить кампанию, пополните её бюджет: без бюджета WB её не запустит")
    client = wb_client.WBClient(decrypt(seller.token_enc), seller.id)
    async with runner.LOCK:
        try:
            advert_id = await client.create_campaign(body.name.strip(), body.nm_ids, body.bid_type, body.payment_type, placements)
        except Exception as e:
            raise _wb_fail(e, "WB не создал кампанию")
        what = (f"#{advert_id} «{body.name}»: {'единая ставка' if body.bid_type == 'unified' else 'ручная ставка, ' + '+'.join(placements)}, "
                f"{'оплата за клики' if body.payment_type == 'cpc' else 'оплата за показы'}, товары {', '.join(map(str, body.nm_ids))}")
        await audit(session, user, "Кампания создана", what, seller_id)
        await session.commit()
        out = {"advert_id": advert_id, "budget": None, "started": False, "warnings": []}
        if body.budget:
            row = BudgetTopup(seller_id=seller_id, advert_id=advert_id, amount=body.budget, source=body.source,
                              status="pending", reason=f"бюджет новой кампании ({user.login})")
            session.add(row)
            await session.commit()
            try:
                row.budget_after = await client.deposit(advert_id, body.budget, body.source)
                row.status = "done"
                out["budget"] = row.budget_after or body.budget
            except wb_client.WBNetworkError as e:
                row.status, row.error = "unknown", str(e)[:500]
                out["warnings"].append("Пополнение: WB не ответил, исход неизвестен — проверьте бюджет в кабинете WB")
            except Exception as e:
                row.status, row.error = "failed", str(e)[:500]
                out["warnings"].append(f"Кампания создана, но бюджет не пополнен: {e}")
            await audit(session, user, "Бюджет новой кампании", f"#{advert_id}: {body.budget} ₽ — {row.status}", seller_id)
            await session.commit()
        if body.start and row.status == "done":
            try:
                await client.start(advert_id)
                out["started"] = True
                await audit(session, user, "Кампания запущена", f"#{advert_id}", seller_id)
                await session.commit()
            except Exception as e:
                out["warnings"].append(f"Кампания создана, но не запущена: {e}. Запустите её в кабинете WB или позже здесь.")
    _resync_soon(seller_id)
    from . import notify
    await notify.send(f"🆕 Кампания {what}" + (f", бюджет {body.budget} ₽" if body.budget else "") + (", запущена" if out["started"] else ""),
                      seller=seller, dedup=False)
    return out


class CampaignProductsIn(BaseModel):
    add: list[int] = Field(default_factory=list, max_length=50)
    delete: list[int] = Field(default_factory=list, max_length=50)


@app.patch("/api/sellers/{seller_id}/campaigns/{advert_id}/products")
async def campaign_products(seller_id: int, advert_id: int, body: CampaignProductsIn, user: Principal = Depends(owner),
                            session: AsyncSession = Depends(get_session)):
    """Добавить товары в кампанию (WB поставит им минимальную ставку) или убрать из неё."""
    if not body.add and not body.delete:
        raise HTTPException(422, "Нечего менять")
    seller = await _ads_writable(session, seller_id)
    items_ = (await session.scalars(select(Item).where(Item.seller_id == seller_id, Item.advert_id == advert_id))).all()
    if not items_:
        raise HTTPException(404, "Кампания не найдена в этом кабинете. Обновите данные, если она создана недавно.")
    if items_[0].status not in (4, 9, 11):
        raise HTTPException(409, "Состав товаров WB меняет только у кампаний, которые готовы к запуску, идут или на паузе")
    inside = {i.nm_id for i in items_}
    if body.delete and not set(inside) - set(body.delete) and not body.add:
        raise HTTPException(409, "В кампании должен остаться хотя бы один товар. Чтобы остановить рекламу, поставьте кампанию на паузу.")
    client = wb_client.WBClient(decrypt(seller.token_enc), seller.id)
    async with runner.LOCK:
        try:
            res = await client.campaign_products(advert_id, [n for n in body.add if n not in inside],
                                                 [n for n in body.delete if n in inside])
        except Exception as e:
            raise _wb_fail(e, "WB не изменил состав кампании")
        gone = set(res["deleted"]) or (set(body.delete) & inside)
        for i in items_:
            if i.nm_id in gone:
                await session.delete(i)
        await audit(session, user, "Товары кампании изменены",
                    f"#{advert_id}: добавлены {res['added'] or body.add or '—'}, убраны {sorted(gone) or '—'}", seller_id)
        await session.commit()
    if body.add:
        _resync_soon(seller_id)
    return res


@app.post("/api/sellers/{seller_id}/halt")
async def halt(seller_id: int, body: HaltIn, user: Principal = Depends(owner), session: AsyncSession = Depends(get_session)):
    """Стоп-кран: сервис ничего не отправляет в WB по кабинету — ставки, пополнения, паузы, ответы, поставки.
    Действует сразу, без перезапуска. Данные собираются как обычно."""
    seller = await seller_or_404(seller_id, session)
    seller.halted = body.on
    await audit(session, user, "Стоп-кран " + ("включён" if body.on else "снят"), "", seller_id)
    await session.commit()
    from . import notify
    await notify.send(("⛔ Стоп-кран включён: сервис ничего не отправляет в WB." if body.on
                       else "▶️ Стоп-кран снят: сервис снова управляет кабинетом по настройкам.") + f" ({user.login})",
                      seller=seller, dedup=False)
    if not body.on and not settings.dry_run:
        _start_queue(seller_id)
    return seller_out(seller, user)


@app.get("/api/sellers/{seller_id}/rollback")
async def rollback_preview(seller_id: int, at: datetime, user: Principal = Depends(owner),
                           session: AsyncSession = Depends(get_session)):
    """Какие ставки были на момент at (по истории ставок) и чем отличаются от текущих."""
    await seller_or_404(seller_id, session)
    return {"rows": await runner.rollback_plan(session, seller_id, at)}


@app.post("/api/sellers/{seller_id}/rollback")
async def rollback_apply(seller_id: int, at: datetime, user: Principal = Depends(owner),
                         session: AsyncSession = Depends(get_session)):
    if settings.dry_run:
        raise HTTPException(409, "Включён DRY_RUN: ставки в WB не отправляются")
    seller = await seller_or_404(seller_id, session)
    if seller.halted:
        raise HTTPException(409, "Включён стоп-кран: в WB ничего не отправляется")
    async with runner.LOCK:
        plan = await runner.rollback_plan(session, seller_id, at)
        done = failed = 0
        for r in plan:
            d = Decision(seller_id=seller_id, advert_id=r["advert_id"], nm_id=r["nm_id"], placement=r["placement"],
                         payment_type=r["payment_type"], old_bid=r["now"], new_bid=r["then"],
                         reason=f"Откат ставок на {at:%d.%m.%Y %H:%M}")
            session.add(d)
            await runner.apply_decision(session, seller, d, user=user.login)
            done, failed = (done + 1, failed) if d.status == "applied" else (done, failed + 1)
        await audit(session, user, "Откат ставок", f"на {at:%d.%m.%Y %H:%M}: применено {done}, ошибок {failed}", seller_id)
        await session.commit()
    return {"applied": done, "failed": failed}


@app.get("/api/sellers/{seller_id}/actions")
async def action_log(seller_id: int, user: Principal = Depends(owner), session: AsyncSession = Depends(get_session)):
    """Журнал действий людей и важных действий сервиса по кабинету (и общих), последние 200."""
    rows = (await session.scalars(select(ActionLog).where(ActionLog.account_id == user.account_id).where(
        (ActionLog.seller_id == seller_id) | (ActionLog.seller_id.is_(None)))
        .order_by(ActionLog.created_at.desc()).limit(200))).all()
    return [as_dict(r) for r in rows]


class TgIn(BaseModel):
    token: str = Field(min_length=20, max_length=200)


@app.get("/api/telegram")
async def tg_status(user: Principal = Depends(owner), session: AsyncSession = Depends(get_session)):
    from . import notify
    return {**await notify.status(session, user.account_id), "can_setup": is_platform(user)}


@app.put("/api/telegram")
async def tg_connect(body: TgIn, user: Principal = Depends(platform), session: AsyncSession = Depends(get_session)):
    from . import notify
    try:
        out = await notify.connect(session, body.token, user.account_id)
    except Exception as e:
        raise HTTPException(422, f"Telegram не принял токен бота: {e}")
    await audit(session, user, "Telegram-бот подключён", out.get("bot") or "")
    await session.commit()
    return out


@app.delete("/api/telegram")
async def tg_disconnect(user: Principal = Depends(platform), session: AsyncSession = Depends(get_session)):
    from . import notify
    await notify.disconnect(session)
    await audit(session, user, "Telegram-бот отключён")
    await session.commit()
    return {"ok": True}


@app.post("/api/telegram/test")
async def tg_test(user: Principal = Depends(owner)):
    from . import notify
    await notify.send(f"🔔 Проверка уведомлений WB Ads AI ({user.login})", dedup=False, account_id=user.account_id)
    return {"ok": True}


@app.get("/api/health")
async def health():
    """Для внешнего мониторинга и healthcheck Docker: 503, если какой-то цикл давно не проходил."""
    from . import reports
    bad = reports.stale(_periods())
    if bad:
        return JSONResponse({"ok": False, "stale": bad}, status_code=503)
    return {"ok": True}


class TokenIn(BaseModel):
    token: str = Field(min_length=20, max_length=2000)


def _scopes_out(res: dict) -> list[dict]:
    return [{"key": k, "name": v[0], "for": v[2], "required": v[3], "ok": res.get(k)} for k, v in wb_client.SCOPES.items()]


# ---------- подключения: видно, какие кабинеты подключены и что с каждым ----------

async def refresh_connection(seller: Seller, token: Optional[str] = None, scopes: Optional[dict] = None,
                             info: Optional[dict] = None) -> None:
    """Проверить доступ кабинета у площадки и запомнить: название продавца, доступы ключа, срок токена."""
    import json as _json
    if seller.platform == "ozon":
        from . import ozon_client, ozon_runner
        api = ozon_runner.seller_api(seller)
        res = {"seller": None, "performance": None}
        try:
            await api.check()
            res["seller"] = True
        except ozon_client.OzonNetworkError:
            pass
        except ozon_client.OzonError:
            res["seller"] = False
        perf = ozon_runner.perf_api(seller)
        if perf is not None:
            try:
                await perf.check()
                res["performance"] = True
            except ozon_client.OzonNetworkError:
                pass
            except ozon_client.OzonError:
                res["performance"] = False
        else:
            res["performance"] = "none"
        if res["seller"]:
            info = await api.info()
            if info:
                seller.legal_name = info["name"]
    else:
        tok = token or decrypt(seller.token_enc)
        res = scopes if scopes is not None else await wb_client.check_scopes(tok)
        info = info or await wb_client.seller_info(tok)
        if info and info.get("sid") and not seller.wb_sid:  # запомненный магазин кабинета не переписываем
            seller.wb_sid = str(info["sid"]).lower()
        if info and (info.get("name") or info.get("trade_mark")):
            seller.legal_name = " · ".join(x for x in (info.get("trade_mark"), info.get("name")) if x)
        seller.token_exp = wb_client.token_expires(tok)
    seller.scopes = _json.dumps(res)
    seller.checked_at = datetime.now(timezone.utc)


def connection_status(seller: Seller) -> dict:
    """Состояние подключения для панели: level ok / warn / error / loading, короткий текст и подробности."""
    import json as _json
    t = datetime.now(timezone.utc)
    from . import ozon_runner
    sc = ozon_runner.scopes_of(seller) or {}
    exp = seller.token_exp if seller.token_exp is None or seller.token_exp.tzinfo else seller.token_exp.replace(tzinfo=timezone.utc)
    issues, level = [], "ok"

    def bump(lv):
        nonlocal level
        order = {"ok": 0, "loading": 1, "warn": 2, "error": 3}
        level = lv if order[lv] > order[level] else level
    if seller.platform == "ozon":
        if sc.get("seller") is False:
            bump("error"); issues.append("Ozon не принимает ключ Seller API — замените ключ")
        if sc.get("performance") == "none":
            issues.append("Реклама Ozon не подключена: добавьте ключ Performance API")
        elif sc.get("performance") is False:
            bump("warn"); issues.append("Ozon не принимает ключ Performance API (реклама)")
        elif sc.get("performance") is True:
            issues.append(f"Реклама Ozon: {ozon_runner.PERF_UNCONFIRMED}, расходы не загружаются")
    else:
        if sc and all(v is False for v in sc.values()):
            bump("error"); issues.append("WB не принимает токен — замените его")
        else:
            miss_req = [wb_client.SCOPES[k][0] for k, v in sc.items() if k in wb_client.SCOPES and v is False and wb_client.SCOPES[k][3]]
            miss_opt = [wb_client.SCOPES[k][0] for k, v in sc.items() if k in wb_client.SCOPES and v is False and not wb_client.SCOPES[k][3]]
            if miss_req:
                bump("error"); issues.append("Нет доступа к обязательным разделам: " + ", ".join(miss_req))
            if miss_opt:
                issues.append("Не подключено: " + ", ".join(miss_opt))
        if exp is not None:
            left = (exp - t).days
            if exp < t:
                bump("error"); issues.append("Срок токена истёк — выпустите новый в ЛК WB и замените")
            elif left < 14:
                bump("warn"); issues.append(f"Токен истекает через {left} дн. — заранее выпустите новый")
    if seller.halted:
        bump("warn"); issues.append("Включён стоп-кран: сервис ничего не отправляет на площадку")
    err = seller.last_error or ""
    if err and seller.platform == "ozon":
        from . import notices
        n = notices.from_error(err, "ozon")
        bump("error" if n["level"] == "error" else "warn"); issues.append(f"{n['section']}: {n['text']}")
    elif err:
        if "ограничил" in err or "лимит" in err.lower():
            bump("warn"); issues.append("Площадка временно ограничила запросы — данные обновятся сами")
        else:
            bump("error"); issues.append("Ошибка обновления: " + err[:200])
    if seller.last_sync is None and level == "ok":
        level = "loading"
    text = {"ok": "Подключён, работает", "loading": "Подключён, данные загружаются", "warn": "Подключён, есть замечания",
            "error": "Требует внимания"}[level]
    return {"level": level, "text": text, "issues": issues}


def _connection_out(x: Seller) -> dict:
    from . import ozon_runner
    return {"id": x.id, "name": x.name, "platform": x.platform, "legal_name": x.legal_name, "currency": x.currency,
            "token_exp": x.token_exp, "checked_at": x.checked_at, "last_sync": x.last_sync, "created_at": x.created_at,
            "autopilot": x.autopilot, "halted": x.halted, "scopes": ozon_runner.scopes_of(x),
            "status": connection_status(x)}


@app.get("/api/notifications")
async def notifications(user: Principal = Depends(auth), session: AsyncSession = Depends(get_session)):
    """Уведомления по кабинетам аккаунта: ограничения WB, сбои обновления, замечания подключения."""
    from . import notices
    out = []
    for x in (await session.scalars(select(Seller).where(Seller.account_id == user.account_id).order_by(Seller.id))).all():
        items = []
        if x.platform == "wb":
            try:
                items += notices.limits(decrypt(x.token_enc))
            except Exception:
                pass
        covered = {i["section"] for i in items}
        if x.last_error and x.platform == "wb":  # у Ozon тот же текст уже в замечаниях подключения
            n = notices.from_error(x.last_error, x.platform)
            if not (n["section"] in covered or (n["level"] != "error" and "ограничил" in x.last_error and items)):
                items.append(n)
        st = connection_status(x)
        for issue in st.get("issues") or []:
            if "ограничила запросы" in issue and items:
                continue
            items.append({"level": "error" if st["level"] == "error" else "info", "section": "Подключение", "text": issue})
        if x.halted:
            items.append({"level": "warn", "section": "Стоп-кран", "text": "Включён стоп-кран: сервис ничего не отправляет в WB по этому кабинету."})
        for i in items:
            out.append({"shop_id": x.id, "shop": x.name, **{k: v for k, v in i.items() if k != "until"}})
    order = {"error": 0, "warn": 1, "info": 2}
    out.sort(key=lambda i: order.get(i["level"], 3))
    return {"items": out, "count": sum(1 for i in out if i["level"] != "info")}


@app.get("/api/connections")
async def connections(user: Principal = Depends(auth), session: AsyncSession = Depends(get_session)):
    """Какие кабинеты подключены и в каком они состоянии. Давно не проверенные — проверяем заново."""
    rows = (await session.scalars(select(Seller).where(Seller.account_id == user.account_id).order_by(Seller.id))).all()
    t = datetime.now(timezone.utc)
    stale = [x for x in rows if x.checked_at is None
             or t - (x.checked_at if x.checked_at.tzinfo else x.checked_at.replace(tzinfo=timezone.utc)) > timedelta(hours=12)]
    if stale:
        await asyncio.gather(*(refresh_connection(x) for x in stale), return_exceptions=True)
        await session.commit()
    return [_connection_out(x) for x in rows]


@app.post("/api/sellers/{seller_id}/check")
async def check_connection(seller_id: int, user: Principal = Depends(owner), session: AsyncSession = Depends(get_session)):
    seller = await seller_or_404(seller_id, session)
    await refresh_connection(seller)
    await session.commit()
    return _connection_out(seller)


@app.get("/api/sellers/{seller_id}/token", dependencies=[Depends(owner)])
async def token_scopes(seller_id: int, session: AsyncSession = Depends(get_session)):
    """Какие категории доступа есть у сохранённого токена. Сам токен не отдаётся."""
    seller = wb_only(await seller_or_404(seller_id, session))
    return {"scopes": _scopes_out(await wb_client.check_scopes(decrypt(seller.token_enc)))}


async def _cabinet_sid(seller: Seller) -> Optional[str]:
    """sid магазина, которому принадлежит кабинет. Старая запись без sid: берём из сохранённого токена (его уже
    принимал WB, работает и после отзыва или истечения срока), иначе спрашиваем WB по нему. None — доказать нечем."""
    if seller.wb_sid:
        return seller.wb_sid
    try:
        old = decrypt(seller.token_enc)
    except Exception:
        return None
    sid = wb_client.token_sid(old) or (await wb_client.seller_info(old) or {}).get("sid")
    return str(sid).lower() if sid else None


@app.put("/api/sellers/{seller_id}/token")
async def replace_token(seller_id: int, body: TokenIn, user: Principal = Depends(owner), session: AsyncSession = Depends(get_session)):
    """Заменить токен WB. Сначала проверяем доступы нового и что он того же магазина: без обязательных категорий
    или без подтверждения от WB ничего не меняем — иначе история и расходы разных магазинов смешаются."""
    seller = wb_only(await seller_or_404(seller_id, session))
    tok = body.token.strip()
    res = await wb_client.check_scopes(tok)
    missing = [wb_client.SCOPES[k][0] for k, v in res.items() if wb_client.SCOPES[k][3] and v is False]
    if all(v is False for v in res.values()):
        raise HTTPException(422, "WB не принял токен ни для одной категории — проверьте, что скопирован весь токен")
    if missing:
        raise HTTPException(422, "В новом токене нет обязательных категорий: " + ", ".join(missing) + ". Токен не сохранён.")
    info = await wb_client.seller_info(tok)
    new_sid = str((info or {}).get("sid") or "").lower()
    if not new_sid:
        raise HTTPException(503, "WB не подтвердил, какому магазину принадлежит новый токен. Токен не сохранён — "
                                 "повторите через несколько минут.")
    old_sid = await _cabinet_sid(seller)
    add_new = ("Чтобы не смешать данные, добавьте этот токен через «Добавить магазин» как новый кабинет — "
               "этот кабинет и его история останутся без изменений.")
    if old_sid is None:
        raise HTTPException(409, "Не получается проверить, того же ли магазина новый токен. Токен не сохранён. " + add_new)
    if new_sid != old_sid:
        raise HTTPException(409, "Это токен другого магазина. Токен не сохранён. " + add_new)
    seller.token_enc = encrypt(tok)
    seller.wb_sid = old_sid
    await refresh_connection(seller, tok, res, info)
    seller.last_error = None
    await audit(session, user, "Токен WB заменён", "", seller_id)
    await session.commit()
    return {"ok": True, "scopes": _scopes_out(res)}


@app.delete("/api/sellers/{seller_id}")
async def delete_seller(seller_id: int, user: Principal = Depends(owner), session: AsyncSession = Depends(get_session)):
    """Удалить кабинет и все его данные: каждая таблица с колонкой seller_id (SQLite без PRAGMA не каскадирует)."""
    seller = await seller_or_404(seller_id, session)
    for table in reversed(Base.metadata.sorted_tables):
        if "seller_id" in table.c and table.name != "sellers":
            await session.execute(table.delete().where(table.c.seller_id == seller_id))
    # SQLite отдаёт освободившийся номер следующему кабинету: отметки загрузки не должны достаться ему
    await session.execute(delete(AppSetting).where(AppSetting.key.in_((f"sales_full:{seller_id}", f"ads_history:{seller_id}", f"ozon_orders:{seller_id}"))))
    await audit(session, user, "Кабинет удалён", seller.name)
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
    if seller.platform == "ozon":  # свой путь: ключ Ozon в WB не уходит
        from . import notices, ozon_runner
        r = await ozon_runner.run_seller(session, seller)
        bad = [notices.from_error(e, "ozon") for e in (r["orders_error"], r["stock_error"]) if e]
        msg = ("Загрузка по этому магазину уже идёт — цифры появятся сами" if r["busy"] else
               " ".join(dict.fromkeys(f"{n['section']}: {n['text']}" for n in bad)) or "Заказы и остатки Ozon обновлены")
        return {"rows": 0, "decisions": 0, "clusters": 0, "cluster_actions": 0, "cluster_error": None, "sales_rows": r["rows"],
                "sales_error": r["orders_error"], "finance_rows": 0, "finance_error": None, "platform": "ozon", "message": msg}
    async with runner.LOCK:  # не пересекаться с плановыми циклами
        try:
            rows = await runner.sync_seller(session, seller)
        except Exception as e:
            await _reset(session, seller)
            await coverage.mark_error(session, seller_id, "ads", str(e))
            await session.commit()
            if not isinstance(e, wb_client.WBWait):
                await runner.distrust_snapshot(session, seller_id)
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
            await coverage.mark_error(session, seller_id, "sales", str(e))
            await session.commit()
        try:  # воронка: не чаще раза в 2 часа — у WB 3 запроса в минуту на всю «Аналитику»
            result["funnel_rows"] = await sales_runner.sync_funnel(session, seller, min_interval_hours=2)
        except Exception as e:
            await _reset(session, seller)
            result["sales_error"] = result.get("sales_error") or f"воронка: {str(e)[:250]}"
        result["finance_rows"], result["finance_error"] = 0, None
        try:  # детальный отчёт о реализации: нужна категория «Финансы»
            result["finance_rows"] = await finance_runner.sync_finance(session, seller, min_interval_hours=1)
        except Exception as e:
            await _reset(session, seller)
            result["finance_error"] = str(e)[:300]
            await coverage.mark_error(session, seller_id, "finance", str(e))
            await session.commit()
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
        d = _item_row(it)
        d["ctr"] = round(it.clicks / it.views * 100, 2) if it.views else None
        d["drr"] = round(it.spend / it.revenue * 100, 1) if it.revenue else None
        out.append(d)
    return out


# ---- автопополнение бюджета кампаний (только руководитель: это деньги) ----

@app.get("/api/sellers/{seller_id}/budgets", dependencies=[Depends(owner)])
async def get_budgets(seller_id: int, session: AsyncSession = Depends(get_session)):
    """Кампании с остатком бюджета (живой запрос к WB), правила пополнения, деньги на счёте и журнал."""
    seller = wb_only(await seller_or_404(seller_id, session))
    camps: dict[int, dict] = {}
    today, counted = runner.msk_now().date().isoformat(), set()
    for it in (await session.scalars(select(Item).where(Item.seller_id == seller_id))).all():
        c = camps.setdefault(int(it.advert_id), {"advert_id": int(it.advert_id), "name": it.name, "status": it.status,
                                                 "spend_today": None, "partial": False, "nm_ids": []})
        c["partial"] = c["partial"] or bool(it.stats_partial) or dayspend.unconfirmed(it, today)
        # зоны одной кампании делят одну статистику: расход товара считаем один раз
        if it.spend_day == today and it.spend_today is not None and (it.advert_id, it.nm_id) not in counted:
            counted.add((it.advert_id, it.nm_id))
            c["spend_today"] = (c["spend_today"] or 0) + it.spend_today
        if it.nm_id not in c["nm_ids"]:
            c["nm_ids"].append(it.nm_id)
    rules = {int(r.advert_id): as_dict(r) for r in (await session.scalars(
        select(BudgetRule).where(BudgetRule.seller_id == seller_id))).all()}
    error, balance, totals = None, {}, {}
    ids = [a for a, c in camps.items() if c["status"] in budget.TOPUP_STATUSES]
    try:
        client = wb_client.WBClient(decrypt(seller.token_enc), seller.id)
        balance = await client.balance()
        totals = await client.budgets(ids) if ids else {}
    except wb_client.WBError as e:
        error = f"WB не ответил: {e}"
    for a, c in camps.items():
        c["budget"] = totals.get(a)
        if c["spend_today"] is not None:
            c["spend_today"] = round(c["spend_today"], 2)
        c["rule"] = rules.get(a) or {"advert_id": a, "enabled": False, "threshold": 500.0, "amount": 1000.0,
                                     "daily_cap": 3000.0, "source": 1, "start_after": False}
        c["topped_today"] = await budget_runner.topped_today(session, seller_id, a)
    log_rows = (await session.scalars(select(BudgetTopup).where(BudgetTopup.seller_id == seller_id)
                                      .order_by(BudgetTopup.id.desc()).limit(100))).all()
    return {"campaigns": sorted(camps.values(), key=lambda c: (c["status"] not in budget.TOPUP_STATUSES, -(c["spend_today"] or 0))),
            "balance": {k: balance.get(k) for k in ("balance", "net", "bonus")}, "error": error,
            "sources": {k: v[0] for k, v in budget.SOURCES.items()}, "min_deposit": budget.MIN_DEPOSIT,
            "dry_run": settings.dry_run, "log": [as_dict(r) for r in log_rows]}


class BudgetRuleIn(BaseModel):
    enabled: bool = False
    threshold: float = Field(500.0, ge=0)
    amount: float = Field(1000.0, ge=0)
    daily_cap: float = Field(3000.0, ge=0)
    source: int = 1
    start_after: bool = False


@app.put("/api/sellers/{seller_id}/budgets/{advert_id}")
async def put_budget_rule(seller_id: int, advert_id: int, body: BudgetRuleIn, user: Principal = Depends(owner),
                          session: AsyncSession = Depends(get_session)):
    await seller_or_404(seller_id, session)
    data = body.model_dump()
    err = budget.check_rule(data)
    if err:
        raise HTTPException(400, err)
    rule = await session.get(BudgetRule, (seller_id, advert_id))
    if rule is None:
        rule = BudgetRule(seller_id=seller_id, advert_id=advert_id)
        session.add(rule)
    for k, v in data.items():
        setattr(rule, k, v)
    await audit(session, user, "Правило пополнения бюджета", f"кампания {advert_id}: " + ", ".join(f"{k}={v}" for k, v in data.items()), seller_id)
    await session.commit()
    return as_dict(rule)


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
    given = body.model_fields_set  # меняем только присланные поля: неполный запрос не выключит ИИ и не сотрёт бюджет
    money = {"ai_enabled", "strategy", "daily_budget", "target_drr", "cost_price"} & given
    if money and not user.is_owner:
        raise HTTPException(403, "ИИ-управление, стратегию, дневной бюджет и себестоимость меняет только руководитель")
    before = {k: getattr(product, k, None) for k in ("ai_enabled", "strategy", "daily_budget", "target_drr", "cost_price")}
    if user.is_owner:  # менеджер не видит и не меняет себестоимость и цель ДРР; маржа считается сама
        if "cost_price" in given:
            cost_changed = product.cost_price != body.cost_price
        if "target_drr" in given:
            product.target_drr = body.target_drr
    if "buyout_pct" in given:
        product.buyout_pct = body.buyout_pct
    if "ai_enabled" in given:
        product.ai_enabled = body.ai_enabled
    if "strategy" in given:
        product.strategy = body.strategy
    if "daily_budget" in given:
        product.daily_budget = body.daily_budget or None
    # stock_days считает сервис из остатков: от клиента не принимаем
    changed = [f"{k}: {before[k]} → {getattr(product, k, None) if k != 'cost_price' else body.cost_price}"
               for k in before if k in given and before[k] != (body.cost_price if k == "cost_price" else getattr(product, k, None))]
    if changed:
        await audit(session, user, f"Товар {body.nm_id}: настройки", "; ".join(changed), seller_id)
    await session.commit()
    if cost_changed:
        await _save_costs(session, seller_id, {body.nm_id: body.cost_price}, valid_from=_cost_day(body.cost_from))
        await session.refresh(product)
    return as_dict(product, skip=() if user.is_owner else OWNER_ONLY_PRODUCT_FIELDS)


# ---------- сводка ----------

def _compare_day(text_: Optional[str]) -> Optional[date]:
    if not text_:
        return None
    try:
        return date.fromisoformat(text_)
    except ValueError:
        raise HTTPException(422, "Дата сравнения — в виде ГГГГ-ММ-ДД")


@app.get("/api/sellers/{seller_id}/dashboard")
async def dashboard_view(seller_id: int, days: int = 7, user: Principal = Depends(auth),
                         session: AsyncSession = Depends(get_session), compare_from: Optional[str] = None):
    """Главный экран: показатели по дням, сравнение с прошлым периодом, куда уходит выручка, проблемы."""
    x = await seller_or_404(seller_id, session)
    days = days if days in dashboard.PERIODS else 7
    sale_rows = (await session.scalars(select(SaleDay).where(SaleDay.seller_id == seller_id))).all()
    sales = [{"nm_id": r.nm_id, "day": r.day, "orders_qty": r.orders_qty, "orders_sum": r.orders_sum,
              "sales_qty": r.sales_qty, "sales_sum": r.sales_sum, "returns_qty": r.returns_qty,
              "buyer_sum": r.buyer_sum or 0, "fbs_qty": r.fbs_qty or 0, "cancels": r.cancels, "subject": r.subject}
             for r in sale_rows]
    ad_rows = (await session.scalars(select(AdDay).where(AdDay.seller_id == seller_id))).all()
    ads = [{"nm_id": a.nm_id, "day": a.day, "spend": a.spend, "views": a.views or 0, "clicks": a.clicks or 0,
            "orders": a.orders or 0} for a in ad_rows]
    funnel = [{"nm_id": f.nm_id, "day": f.day, "open_count": f.open_count, "cart_count": f.cart_count,
               "order_count": f.order_count} for f in (await session.scalars(
                   select(FunnelDay).where(FunnelDay.seller_id == seller_id))).all()]
    products = (await session.scalars(select(Product).where(Product.seller_id == seller_id))).all()
    margins = {}
    if user.is_owner:  # маржа дня = маржа сейчас + себестоимость сейчас − себестоимость того дня
        book = await finance_runner.cost_book(session, seller_id)
        for p in products:
            # до себестоимости: из финотчёта, а у старых записей — маржа + себестоимость. Себестоимость дня
            # вычитается, где указана; где нет — прибыль без неё (панель помечает, что она завышена)
            gross = p.margin_gross if p.margin_gross is not None else (
                p.margin + p.cost_price if p.margin is not None and p.cost_price is not None else None)
            if gross is not None:
                margins[p.nm_id] = (lambda base, nm: lambda day: base - (book.at(nm, day) or 0))(gross, p.nm_id)
    end = runner.msk_now().date() - timedelta(days=1)  # период — закрытые сутки МСК, сегодняшние ещё идут
    prev_from = _compare_day(compare_from) or end - timedelta(days=2 * days - 1)
    lo = min(prev_from, end - timedelta(days=days - 1)).isoformat()
    sales_known, sales_gaps = await coverage.known_days(session, seller_id, "sales", lo, end.isoformat())
    ads_known, ads_gaps = await coverage.known_days(session, seller_id, "ads", lo, end.isoformat())
    out = dashboard.build(sales, ads, margins, days, end, funnel=funnel, funnel_from=min((f["day"] for f in funnel), default=None),
                          sales_known=sales_known, ads_known=ads_known, prev_from=prev_from)
    out["gaps"] = {k: coverage.gap_text({d: w for d, w in g.items() if out["from"] <= d <= out["to"]})
                   for k, g in (("sales", sales_gaps), ("ads", ads_gaps))}
    stock_rows = (await session.scalars(select(Stock).where(Stock.seller_id == seller_id))).all()
    stocks = {s.nm_id: {"quantity": s.quantity, "wb_quantity": s.wb_quantity, "mp_quantity": s.mp_quantity,
                        "in_way": s.in_way, "balance_sum": s.balance_sum} for s in stock_rows}
    info = _product_info(sale_rows, stock_rows)
    cur, prev = (out["from"], out["to"]), (out["previous"][0]["day"], out["previous"][-1]["day"])
    digest = await sales_runner.get_digest(session, seller_id)
    for p in digest["products"]:  # выкуп за 30 дней — только когда заказов достаточно
        if p["nm_id"] in info and (p.get("orders_qty_30") or 0) >= sales_runner.BUYOUT_MIN_ORDERS:
            info[p["nm_id"]]["buyout_pct"] = p.get("buyout_pct_30")
    out["products"] = dashboard.products_table(sales, ads, funnel, margins, stocks, info, cur, prev,
                                                ads_complete=out["totals"]["ads_known"])
    out["spp_subjects"] = dashboard.spp_by_subject(sales, [r["day"] for r in out["current"]], [r["day"] for r in out["previous"]])
    week = [(end - timedelta(days=i)).isoformat() for i in range(6, -1, -1)]
    prev_week = [(end - timedelta(days=i)).isoformat() for i in range(13, 6, -1)]
    spp_week = dashboard.spp_by_subject(sales, week, prev_week)
    out["heatmap"] = dashboard.heatmap(sales, [r["day"] for r in out["current"]], 20, info)
    out["regions"] = dashboard.regions([{"day": r.day, "okrug": r.okrug, "region": r.region, "orders_qty": r.orders_qty,
                                          "orders_sum": r.orders_sum, "fbs_qty": r.fbs_qty} for r in (await session.scalars(
                                              select(RegionDay).where(RegionDay.seller_id == seller_id, RegionDay.day >= out["from"]))).all()],
                                        out["from"], out["to"])
    out["stock"] = {"total": sum(s["quantity"] or 0 for s in stocks.values()),
                    "wb": sum(s["wb_quantity"] or 0 for s in stocks.values()),
                    "mp": sum(s["mp_quantity"] or 0 for s in stocks.values()),
                    # Ozon отдаёт остатки без цены: стоимость неизвестна, а не ноль
                    "retail_value": None if x.platform == "ozon" and stocks and all(s["balance_sum"] is None for s in stocks.values())
                    else round(sum(s["balance_sum"] or 0 for s in stocks.values()), 2),
                    "cost_value": None}
    if user.is_owner:  # капитализация по себестоимости — только где она указана
        priced = {p.nm_id: p.cost_price for p in products if p.cost_price is not None}
        if priced:
            out["stock"]["cost_value"] = round(sum((stocks.get(nm, {}).get("quantity") or 0) * c for nm, c in priced.items()), 2)
            out["stock"]["cost_covered"] = sum(1 for nm in priced if stocks.get(nm, {}).get("quantity"))
    out["alerts"] = dashboard.spp_alerts(spp_week) + digest["alerts"]
    week_ago = (runner.msk_now() - timedelta(days=7)).strftime("%Y-%m-%d")
    for e in (await session.scalars(select(WbEvent).where(  # важные изменения WB за неделю
            WbEvent.seller_id == seller_id, WbEvent.date >= week_ago, WbEvent.importance >= 2,
            WbEvent.relevant.is_not(False)).order_by(WbEvent.importance.desc(), WbEvent.date.desc()).limit(5))).all():
        if e.kind == "penalty" and not user.is_owner:
            continue
        out["alerts"].append(f"WB, {e.date[8:10]}.{e.date[5:7]}: {e.title}" + (f" — {e.facts}" if e.facts and e.kind in ("news", "notice") else ""))
    out["stock_total"] = digest["stock_total"]
    out["out_of_stock"] = sum(1 for p in digest["products"] if (p.get("stock") or 0) == 0 and (p.get("orders_qty_30") or 0) > 0)
    out["low_stock"] = sorted(
        [{"nm_id": p["nm_id"], "article": p["article"], "days_left": p["days_left"], "stock": p["stock"],
          "orders_qty_7": p["orders_qty_7"]}
         for p in digest["products"] if p.get("days_left") is not None and p["days_left"] < 14 and p.get("orders_qty_7")],
        key=lambda p: p["days_left"])[:8]
    if not sales_logic.buyouts_loaded(x.platform, sale_rows):
        dashboard.hide_buyouts(out)
    if not user.is_owner:
        for k in ("current", "previous"):
            for r in out[k]:
                r["profit"] = None
        for p in out["products"]:
            p["profit"] = None
        out["totals"]["profit"] = out["prev_totals"]["profit"] = out["delta"]["profit"] = None
        return out
    fin = await finance_runner.get_report(session, seller_id, days)
    out["structure"] = dashboard.revenue_structure(fin["totals"], fin["shop_costs"])
    pen = {p["nm_id"]: p["penalty"] for p in fin["products"] if p.get("penalty")}
    for p in out["products"]:  # штрафы товара по финотчёту за тот же период
        p["penalty"] = pen.get(p["nm_id"])
    out["finance_period"] = fin["period"]
    t = fin["totals"]
    net = t.get("net_qty") or 0
    out["finance"] = {  # по финотчёту WB за период: в нём есть только закрытые недели
        "revenue": t.get("revenue"), "for_pay": t.get("for_pay"), "wb_fee": t.get("wb_fee"),
        "wb_fee_pct": round(t["wb_fee"] / t["revenue"] * 100, 1) if t.get("revenue") else None,
        "commission_rate_pct": t.get("commission_rate_pct"), "commission_rub": t.get("commission_rub"),
        "spp_rub": t.get("spp_rub"), "spp_pct": t.get("spp_pct"),
        "logistics": round((t.get("logistics") or 0) + (t.get("rebill") or 0), 2),
        "logistics_unit": round(((t.get("logistics") or 0) + (t.get("rebill") or 0)) / net, 1) if net > 0 else None,
        # хранение и штрафы WB часто начисляет на магазин целиком (без товара) — их тоже считаем
        "storage": round((t.get("storage") or 0) + (fin["shop_costs"].get("storage") or 0), 2),
        "penalty": round((t.get("penalty") or 0) + (fin["shop_costs"].get("penalty") or 0), 2),
        "penalty_pct": round(((t.get("penalty") or 0) + (fin["shop_costs"].get("penalty") or 0)) / t["revenue"] * 100, 2) if t.get("revenue") else None,
        "deduction": round((t.get("deduction") or 0) + (fin["shop_costs"].get("deduction") or 0), 2), "cogs": t.get("cogs"), "profit": t.get("profit"),
        "margin_pct": t.get("margin_pct"), "tax": t.get("tax"), "tax_label": t.get("tax_label"),
        "tax_pct_profit": t.get("tax_pct_profit"), "tax_pct_revenue": t.get("tax_pct_revenue"),
        "roi": round(t["profit"] / t["cogs"] * 100, 1) if t.get("cogs") and not fin["missing_cost"] else None,
        "net_qty": net}
    out["missing_cost"] = len(fin["missing_cost"])
    ranked = [p for p in fin["products"] if p["profit"] is not None]
    out["top_profit"] = [{k: p[k] for k in ("nm_id", "article", "profit", "revenue", "margin_pct", "net_qty")}
                         for p in sorted(ranked, key=lambda p: -p["profit"])[:5] if p["profit"] > 0]
    out["worst_profit"] = [{k: p[k] for k in ("nm_id", "article", "profit", "revenue", "margin_pct", "ads")}
                           for p in sorted(ranked, key=lambda p: p["profit"])[:5] if p["profit"] < 0]
    return out


# ---------- общий дашборд по всем магазинам аккаунта ----------

SUM_KEYS = ("orders_qty", "orders_sum", "sales_qty", "sales_sum", "returns_qty", "ad_spend", "ad_spend_known", "profit",
            "ad_views", "ad_clicks", "ad_orders", "cancels")


@app.get("/api/summary/dashboard")
async def summary_dashboard(days: int = 7, user: Principal = Depends(auth), session: AsyncSession = Depends(get_session)):
    """Общая «Сводка» по всем магазинам аккаунта — та же форма, что у магазина, суммы в рублях."""
    from . import dashboard_all
    days = days if days in dashboard.PERIODS else 7
    parts, failed = [], []
    for x in (await session.scalars(select(Seller).where(Seller.account_id == user.account_id).order_by(Seller.id))).all():
        try:
            parts.append(({"id": x.id, "name": x.name, "currency": x.currency}, await dashboard_view(x.id, days, user, session)))
        except Exception:
            log.exception("общая сводка, кабинет %s", x.id)
            failed.append(x.name)
            parts.append(({"id": x.id, "name": x.name, "currency": x.currency}, None))
    out = dashboard_all.merge(parts)
    out["shops_count"], out["failed"] = len(parts), failed
    return out


@app.get("/api/summary")
async def summary(days: int = 7, user: Principal = Depends(auth), session: AsyncSession = Depends(get_session)):
    """Все магазины аккаунта. Доли показываем, только когда в итог целиком вошли все магазины."""
    out = await _summary(days, user, session)
    if not out["totals"]["complete"]:
        for r in out["shops"]:
            r["share_pct"] = None
    return out


async def _summary(days: int, user: Principal, session: AsyncSession) -> dict:
    """Все магазины аккаунта: итоги каждого (из той же сводки, что экран магазина) и общий итог в рублях.
    Ошибка одного магазина не ломает остальные — у него будет пометка."""
    days = days if days in dashboard.PERIODS else 7
    shops, by_day = [], {}
    tot = {k: 0.0 for k in SUM_KEYS}
    prev = {k: 0.0 for k in SUM_KEYS}
    prev_ok, profit_known = True, user.is_owner
    known_spend: list[float] = []
    ad_by_day, days_partial = {}, set()
    full = ads_full = True  # все магазины вошли в итог целиком; иначе динамику и доли не показываем
    from . import dashboard_all
    for x in (await session.scalars(select(Seller).where(Seller.account_id == user.account_id).order_by(Seller.id))).all():
        row = {"id": x.id, "name": x.name, "platform": x.platform, "currency": x.currency, "halted": x.halted,
               "autopilot": x.autopilot, "last_sync": x.last_sync, "last_error": x.last_error}
        try:
            d = await dashboard_view(x.id, days, user, session)
        except Exception as e:
            log.exception("общий дашборд, кабинет %s", x.id)
            row["error"] = str(e)[:200]
            full = False
            shops.append(row)
            continue
        t, tp = d["totals"], d["prev_totals"]
        fin = d.get("finance") or {}
        row.update({"totals": {k: t.get(k) for k in (*SUM_KEYS, "drr", "avg_check", "buyout_pct", "ads_known")},
                    "delta": {k: d["delta"].get(k) for k in ("orders_sum", "orders_qty", "ad_spend", "profit", "drr")},
                    "for_pay": fin.get("for_pay"), "margin_pct": fin.get("margin_pct"),
                    "stock_total": d.get("stock_total"), "out_of_stock": d.get("out_of_stock"),
                    "low_stock": len(d.get("low_stock") or []), "alerts": len(d.get("alerts") or []),
                    "profit_coverage_pct": d.get("profit_coverage_pct"), "missing_cost": d.get("missing_cost")})
        why = dashboard_all.usable({"currency": x.currency}, d)
        spend = dashboard_all.known_ad_spend({"currency": x.currency}, d)
        if spend is not None:
            known_spend.append(spend)
        if (x.currency or "RUB") == "RUB":  # по дням — тоже известная часть всех рублёвых магазинов
            for r in d["current"]:
                v = r.get("ad_spend_known", r.get("ad_spend"))
                if v is not None:
                    ad_by_day[r["day"]] = round(ad_by_day.get(r["day"], 0) + v, 2)
                if not r.get("ads_known", v is not None):
                    days_partial.add(r["day"])
        row["data"] = {"known": t.get("known"), "ads_known": t.get("ads_known"), "excluded": why, "gaps": d.get("gaps")}
        full, ads_full = full and why is None and bool(t.get("known", True)), ads_full and bool(t.get("ads_known", True))
        if why:
            shops.append(row)
            continue
        for k in SUM_KEYS:
            tot[k] += t.get(k) or 0
            if tp.get(k) is None:
                prev_ok = prev_ok and k in ("profit",)
            prev[k] += tp.get(k) or 0
        if t.get("profit") is None:
            profit_known = False
        for r in d["current"]:
            day = by_day.setdefault(r["day"], {"day": r["day"], "orders_sum": 0.0, "orders_qty": 0,
                                               "profit": 0.0, "by_shop": {}})
            day["orders_sum"] += r.get("orders_sum") or 0
            day["orders_qty"] += r.get("orders_qty") or 0
            day["profit"] += r.get("profit") or 0
            day["by_shop"][x.id] = r.get("orders_sum")
        shops.append(row)

    def pct(a, b):
        return round((a - b) / b * 100, 1) if b else None
    tot = {k: round(v, 2) for k, v in tot.items()}
    # известная часть — по всем рублёвым магазинам; ни одного известного рубля — это не «от 0»
    tot["ad_spend_known"] = round(sum(known_spend), 2) if known_spend else None
    # магазин вне общего итога — общий расход тоже неполный, а не только заказы
    ads_full = ads_full and not any((r.get("data") or {}).get("excluded", True) for r in shops)
    tot["complete"], tot["ads_complete"] = full, ads_full
    prev_ok = prev_ok and full
    if shops and not any((r.get("data") or {}).get("excluded", True) is None for r in shops):  # складывать нечего — это не ноль
        tot = {**{k: None for k in tot}, "ad_spend_known": tot["ad_spend_known"], "complete": full, "ads_complete": ads_full}
    if not ads_full:  # как на главной: при неполной рекламе расход — известная часть
        tot["ad_spend"] = tot["ad_spend_known"]
    # магазин вне итога (не собран, нет заказов, другая валюта) — расход за день тоже не полный
    short = any((r.get("data") or {}).get("excluded", True) for r in shops)
    for day, row in by_day.items():
        row["ad_spend"], row["ads_complete"] = ad_by_day.get(day), not short and day not in days_partial
    tot["drr"] = round(tot["ad_spend"] / tot["orders_sum"] * 100, 1) if tot["orders_sum"] and full and ads_full else None
    tot["avg_check"] = round(tot["orders_sum"] / tot["orders_qty"]) if tot["orders_qty"] else None
    if not profit_known:
        tot["profit"] = None
    delta = {k: pct(tot[k], prev[k]) for k in ("orders_sum", "orders_qty", "ad_spend")
             if k != "ad_spend" or ads_full} if prev_ok else {}
    if prev_ok and tot["drr"] is not None and prev["orders_sum"]:
        delta["drr"] = round(tot["drr"] - prev["ad_spend"] / prev["orders_sum"] * 100, 1)
    if profit_known and prev_ok and ads_full:
        delta["profit"] = pct(tot["profit"], prev["profit"])
    for r in shops:
        t = r.get("totals") or {}
        r["share_pct"] = round((t.get("orders_sum") or 0) / tot["orders_sum"] * 100, 1) if tot["orders_sum"] else None
    # account_id — только из авторизованного пользователя (строкой), чтобы потребитель сверил привязку; и при пустых данных
    # расход известен, а заказы в этот день не вошли ни от одного магазина: день не теряется, заказы — неизвестны
    for day, spend in ad_by_day.items():
        by_day.setdefault(day, {"day": day, "orders_sum": None, "orders_qty": None, "profit": None, "by_shop": {},
                                "ad_spend": spend, "ads_complete": False})
    return {"account_id": str(user.account_id), "days": days, "totals": tot, "delta": delta, "shops": shops,
            "daily": sorted(by_day.values(), key=lambda r: r["day"])}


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
    today, hist = runner.msk_now().date().isoformat(), {}
    for c in (await session.scalars(select(CostPrice).where(CostPrice.seller_id == seller_id))).all():
        h = hist.setdefault(c.nm_id, {"n": 0, "from": None})
        h["n"] += 1
        if c.valid_from <= today and (h["from"] is None or c.valid_from > h["from"]):
            h["from"] = c.valid_from
    spp_map, subjects = await _spp_now(session, seller_id)
    for r in rows:
        h = hist.get(r["nm_id"], {})
        r["cost_from"], r["cost_versions"] = h.get("from"), h.get("n", 0)
        r["subject"] = subjects.get(r["nm_id"])
        r["spp"] = spp_map.get(r["subject"])
        r["buyer_price"] = round(r["price"] * (1 - r["spp"] / 100)) if r.get("price") and r["spp"] is not None else None
    return {**meta, "products": rows, "spp_subjects": spp_map}


async def _spp_now(session, seller_id: int) -> tuple[dict[str, float], dict[int, str]]:
    """СПП по категориям за последние 7 дней и категория каждого товара."""
    today = runner.msk_now().date()
    week = [(today - timedelta(days=i)).isoformat() for i in range(6, -1, -1)]
    rows = (await session.scalars(select(SaleDay).where(SaleDay.seller_id == seller_id))).all()
    subjects = {r.nm_id: r.subject for r in rows if r.subject}
    sales = [{"nm_id": r.nm_id, "day": r.day, "subject": r.subject, "orders_qty": r.orders_qty,
              "orders_sum": r.orders_sum, "buyer_sum": r.buyer_sum or 0} for r in rows if r.day >= week[0]]
    return {x["subject"]: x["spp"] for x in dashboard.spp_by_subject(sales, week, []) if x["spp"] is not None}, subjects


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
    costs: dict[int, Optional[float]] = {}  # nm_id -> себестоимость; None — стереть всю историю товара
    targets: dict[int, Optional[float]] = {}  # nm_id -> своя цель ДРР, %; None — от себестоимости
    valid_from: Optional[date] = None  # с какого дня действует новая себестоимость; пусто — сегодня


def _cost_day(d) -> str:
    """Дата начала действия себестоимости: не в будущем (цена «сейчас» должна быть известна) и не раньше 2015."""
    today = runner.msk_now().date()
    if d is None:
        return today.isoformat()
    if isinstance(d, str):
        try:
            d = date.fromisoformat(d.strip())
        except ValueError:
            raise HTTPException(422, f"Дата «{d}» — нужен формат ГГГГ-ММ-ДД")
    if d > today:
        raise HTTPException(422, "Себестоимость нельзя задать на будущую дату: укажите её в день, когда она начнёт действовать")
    if d.year < 2015:
        raise HTTPException(422, "Слишком ранняя дата себестоимости")
    return d.isoformat()


async def _save_costs(session, seller_id: int, values: dict[int, Optional[float]],
                      targets: Optional[dict[int, Optional[float]]] = None, valid_from: Optional[str] = None,
                      entries: Optional[list[tuple[int, float, Optional[str]]]] = None) -> int:
    """values — новая себестоимость с даты valid_from (None — удалить историю товара);
    entries — записи (товар, себестоимость, дата или None = valid_from), например из файла."""
    valid_from = valid_from or _cost_day(None)
    products = {p.nm_id: p for p in (await session.scalars(
        select(Product).where(Product.seller_id == seller_id))).all()}
    existing = {(c.nm_id, c.valid_from): c for c in (await session.scalars(
        select(CostPrice).where(CostPrice.seller_id == seller_id))).all()}
    book = await finance_runner.cost_book(session, seller_id)
    todo = [(nm, cost, valid_from) for nm, cost in values.items()] + [
        (nm, cost, day or valid_from) for nm, cost, day in (entries or [])]
    for nm, cost, day in todo:
        if cost is not None and (cost < 0 or cost > 10_000_000):
            raise HTTPException(422, f"Себестоимость артикула {nm}: {cost} — вне разумных пределов")
        if nm not in products:
            products[nm] = Product(seller_id=seller_id, nm_id=nm)
            session.add(products[nm])
        if cost is None:
            await session.execute(delete(CostPrice).where(CostPrice.seller_id == seller_id, CostPrice.nm_id == nm))
            existing = {k: v for k, v in existing.items() if k[0] != nm}
        elif (nm, day) in existing:
            existing[(nm, day)].cost = round(cost, 2)
        elif book.at(nm, day) == round(cost, 2) and nm in book:
            continue  # та же цена уже действует в этот день: лишняя запись истории не нужна
        else:
            existing[(nm, day)] = CostPrice(seller_id=seller_id, nm_id=nm, valid_from=day, cost=round(cost, 2))
            session.add(existing[(nm, day)])
    await session.flush()
    await _sync_current_costs(session, seller_id, products)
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
    return len({nm for nm, _, _ in todo})


async def _sync_current_costs(session, seller_id: int, products: dict) -> None:
    """products.cost_price — себестоимость, действующая сегодня (по ней считаются маржа и цели ДРР)."""
    book = await finance_runner.cost_book(session, seller_id)
    today = runner.msk_now().date().isoformat()
    for nm, prod in products.items():
        prod.cost_price = book.current(nm, today)


@app.put("/api/sellers/{seller_id}/costs", dependencies=[Depends(owner)])
async def put_costs(seller_id: int, body: CostsIn, session: AsyncSession = Depends(get_session)):
    await seller_or_404(seller_id, session)
    await _save_costs(session, seller_id, body.costs, body.targets, _cost_day(body.valid_from))
    return {"updated": len(set(body.costs) | set(body.targets))}


class TaxIn(BaseModel):
    valid_from: date
    mode: str = Field(pattern="^(none|usn6|usn15|ausn8|ausn20|osno)$")
    rate: float = Field(ge=0, le=50)
    vat_rate: float = Field(default=0, ge=0, le=30)
    base: str = Field(default="revenue", pattern="^(revenue|for_pay)$")


@app.get("/api/sellers/{seller_id}/taxes", dependencies=[Depends(owner)])
async def get_taxes(seller_id: int, session: AsyncSession = Depends(get_session)):
    await seller_or_404(seller_id, session)
    rows = (await session.scalars(select(TaxRate).where(TaxRate.seller_id == seller_id)
                                  .order_by(TaxRate.valid_from.desc()))).all()
    today = runner.msk_now().date().isoformat()
    current = next((r for r in rows if r.valid_from <= today), None)
    return {"modes": taxes.MODES, "defaults": taxes.DEFAULT_RATE, "bases": taxes.BASES, "vat_rates": taxes.VAT_RATES,
            "hints": taxes.HINTS, "no_vat": taxes.NO_VAT, "on_turnover": taxes.ON_TURNOVER,
            "current": as_dict(current) if current else None,
            "history": [as_dict(r) for r in rows]}


@app.put("/api/sellers/{seller_id}/taxes", dependencies=[Depends(owner)])
async def put_tax(seller_id: int, body: TaxIn, session: AsyncSession = Depends(get_session)):
    """Режим и ставки с даты valid_from. Та же дата — запись заменяется; прошлые периоды не меняются."""
    await seller_or_404(seller_id, session)
    if body.valid_from.year < 2015 or body.valid_from > runner.msk_now().date() + timedelta(days=366):
        raise HTTPException(422, "Дата вне допустимого диапазона")
    err = taxes.check(body.model_dump())
    if err:
        raise HTTPException(422, err)
    day = body.valid_from.isoformat()
    row = await session.scalar(select(TaxRate).where(TaxRate.seller_id == seller_id, TaxRate.valid_from == day))
    if row is None:
        row = TaxRate(seller_id=seller_id, valid_from=day)
        session.add(row)
    row.mode, row.rate, row.vat_rate, row.base = body.mode, body.rate, body.vat_rate, body.base
    await session.commit()
    await finance_runner.update_economics(session, seller_id)
    return as_dict(row)


@app.delete("/api/sellers/{seller_id}/taxes/{entry_id}", dependencies=[Depends(owner)])
async def delete_tax(seller_id: int, entry_id: int, session: AsyncSession = Depends(get_session)):
    await seller_or_404(seller_id, session)
    row = await session.get(TaxRate, entry_id)
    if row is None or row.seller_id != seller_id:
        raise HTTPException(404, "Запись не найдена")
    await session.delete(row)
    await session.commit()
    await finance_runner.update_economics(session, seller_id)
    return {"ok": True}


@app.get("/api/sellers/{seller_id}/costs/history", dependencies=[Depends(owner)])
async def cost_history(seller_id: int, nm_id: int, session: AsyncSession = Depends(get_session)):
    await seller_or_404(seller_id, session)
    rows = (await session.scalars(select(CostPrice).where(
        CostPrice.seller_id == seller_id, CostPrice.nm_id == nm_id).order_by(CostPrice.valid_from.desc()))).all()
    return [{"id": r.id, "valid_from": r.valid_from, "cost": r.cost} for r in rows]


@app.delete("/api/sellers/{seller_id}/costs/history/{entry_id}", dependencies=[Depends(owner)])
async def delete_cost_entry(seller_id: int, entry_id: int, session: AsyncSession = Depends(get_session)):
    await seller_or_404(seller_id, session)
    row = await session.get(CostPrice, entry_id)
    if row is None or row.seller_id != seller_id:
        raise HTTPException(404, "Запись не найдена")
    await session.delete(row)
    await session.flush()
    products = {p.nm_id: p for p in (await session.scalars(select(Product).where(
        Product.seller_id == seller_id, Product.nm_id == row.nm_id))).all()}
    await _sync_current_costs(session, seller_id, products)
    await session.commit()
    await finance_runner.update_economics(session, seller_id)
    return {"ok": True}


@app.get("/api/sellers/{seller_id}/costs/template", dependencies=[Depends(owner)])
async def costs_template(seller_id: int, session: AsyncSession = Depends(get_session)):
    await seller_or_404(seller_id, session)
    rows = await _all_products(session, seller_id)
    current: dict[int, str] = {}
    today = runner.msk_now().date().isoformat()
    for c in (await session.scalars(select(CostPrice).where(CostPrice.seller_id == seller_id))).all():
        if c.valid_from <= today and c.valid_from > current.get(c.nm_id, ""):
            current[c.nm_id] = c.valid_from
    for r in rows:
        r["cost_from"] = current.get(r["nm_id"])
    data = costs.template(rows)
    return Response(data, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": "attachment; filename*=UTF-8''sebestoimost.xlsx"})


@app.post("/api/sellers/{seller_id}/costs/import", dependencies=[Depends(owner)])
async def costs_import(seller_id: int, file: UploadFile = File(...), valid_from: Optional[str] = Form(None),
                       session: AsyncSession = Depends(get_session)):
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
    day = _cost_day(valid_from or None)
    entries = [(e["nm_id"], e["cost"], _cost_day(e["valid_from"]) if e["valid_from"] else None) for e in result["entries"]]
    updated = await _save_costs(session, seller_id, {}, valid_from=day, entries=entries) if entries else 0
    return {"updated": updated, "skipped": result["skipped"], "errors": result["errors"]}


def _product_info(sale_rows, stock_rows) -> dict[int, dict]:
    """Артикул продавца и ABC по заказам за 30 дней — для таблиц и плана поставок."""
    since = (runner.msk_now().date() - timedelta(days=29)).isoformat()
    info: dict[int, dict] = {}
    revenue: dict[int, float] = {}
    for r in sale_rows:
        x = info.setdefault(r.nm_id, {"article": None})
        x["article"] = x["article"] or r.article
        if r.day >= since:
            revenue[r.nm_id] = revenue.get(r.nm_id, 0.0) + (r.orders_sum or 0)
    for s in stock_rows:
        x = info.setdefault(s.nm_id, {"article": None})
        x["article"] = x["article"] or s.article
    groups = finance.abc(revenue)
    for nm, x in info.items():
        x["abc"] = groups.get(nm)
    return info


async def _supply_plan(session, seller_id: int, cover_days: int) -> dict:
    since = (runner.msk_now().date() - timedelta(days=supply.PERIOD_DAYS - 1)).isoformat()
    regions = [{"nm_id": r.nm_id, "okrug": r.okrug, "orders_qty": r.orders_qty} for r in (await session.scalars(
        select(RegionDay).where(RegionDay.seller_id == seller_id, RegionDay.day >= since))).all()]
    stock_rows = (await session.scalars(select(Stock).where(Stock.seller_id == seller_id))).all()
    stocks = {s.nm_id: {"quantity": s.quantity, "wb_quantity": s.wb_quantity, "mp_quantity": s.mp_quantity,
                        "in_way": s.in_way} for s in stock_rows}
    sale_rows = (await session.scalars(select(SaleDay).where(SaleDay.seller_id == seller_id))).all()
    out = supply.plan(regions, stocks, _product_info(sale_rows, stock_rows), cover_days)
    recent = [r for r in sale_rows if r.day >= since]
    orders, fbs = sum(r.orders_qty for r in recent), sum(r.fbs_qty or 0 for r in recent)
    out["fbs_share"] = round(fbs / orders * 100, 1) if orders else None
    # незагруженный день — не день без заказов: спрос по такому плану занижен. Сегодняшние сутки ещё идут.
    yesterday = (runner.msk_now().date() - timedelta(days=1)).isoformat()
    _, gaps = await coverage.known_days(session, seller_id, "sales", since, yesterday)
    out["gaps"] = coverage.gap_text(gaps) or None
    return out


# ---------- свой склад или склад WB (fulfillment.py) и ежедневные советы менеджера ----------

async def _fulfillment(session, seller_id: int, with_finance: bool = True) -> dict:
    """Сравнение FBS и FBO по каждому товару: данные собирает здесь, считает fulfillment.compare."""
    plan = await _supply_plan(session, seller_id, 30)
    rule = await runner.get_rule(session, seller_id)
    params = {"fbs_cost_unit": rule.fbs_cost_unit or 0, "supply_cost_liter": rule.supply_cost_liter or 0,
              "wb_cover_days": rule.wb_cover_days or 30}
    since = (runner.msk_now().date() - timedelta(days=29)).isoformat()
    agg: dict[int, dict] = {}
    for r in (await session.scalars(select(SaleDay).where(SaleDay.seller_id == seller_id, SaleDay.day >= since))).all():
        a = agg.setdefault(r.nm_id, {"qty": 0, "sum": 0.0, "fbs": 0, "subject": None})
        a["qty"] += r.orders_qty or 0
        a["sum"] += r.orders_sum or 0
        a["fbs"] += r.fbs_qty or 0
        a["subject"] = a["subject"] or r.subject
    comm = {c.subject: {"fbs": c.fbs, "fbw": c.fbw} for c in (await session.scalars(
        select(CommissionRate).where(CommissionRate.seller_id == seller_id))).all()}
    today = runner.msk_now().date().isoformat()
    tday = await session.scalar(select(func.max(TariffWarehouse.day)).where(
        TariffWarehouse.seller_id == seller_id, TariffWarehouse.day <= today))
    tariffs = await news_runner._snapshot(session, seller_id, tday) if tday else []
    vols = {p.nm_id: (p.volume_l, p.volume_source) for p in (await session.scalars(
        select(Product).where(Product.seller_id == seller_id))).all()}
    fact = {}
    if with_finance:  # фактическая логистика на штуку по финотчёту — для сверки с тарифной оценкой
        for p in (await finance_runner.get_report(session, seller_id, 30))["products"]:
            if (p.get("net_qty") or 0) >= 3:
                fact[p["nm_id"]] = round(((p.get("logistics") or 0) + (p.get("rebill") or 0)) / p["net_qty"], 1)
    rows = []
    by_nm = {r["nm_id"]: r for r in plan["products"]}
    info = _product_info((await session.scalars(select(SaleDay).where(SaleDay.seller_id == seller_id))).all(), [])
    for nm in set(by_nm) | set(agg):
        a = agg.get(nm) or {}
        r = by_nm.get(nm) or {"nm_id": nm, "article": (info.get(nm) or {}).get("article"), "stock": None,
                              "stock_wb": None, "stock_mp": None, "ship_to_wb": None, "best_okrugs": []}
        if not a.get("qty") and not r.get("stock"):
            continue
        rows.append(fulfillment.compare({
            "nm_id": nm, "article": r["article"], "subject": a.get("subject"),
            # скорость — по всем заказам за 30 дней (в плане поставок — только заказы с известным регионом)
            "price": round(a["sum"] / a["qty"], 2) if a.get("qty") else None,
            "per_day": round(a.get("qty", 0) / 30, 2),
            "fbs_share": round(a["fbs"] / a["qty"] * 100) if a.get("qty") else None,
            "volume": (vols.get(r["nm_id"]) or (None, None))[0], "volume_source": (vols.get(r["nm_id"]) or (None, None))[1],
            "stock_wb": r["stock_wb"], "stock_mp": r["stock_mp"], "ship_to_wb": r["ship_to_wb"],
            "best_okrugs": [o["okrug"] for o in r["best_okrugs"]], "logistics_fact": fact.get(nm)},
            comm.get(a.get("subject")), tariffs, params))
    order = {"на склад WB": 0, "без разницы": 1, "свой склад": 2, "нет данных": 3}
    rows.sort(key=lambda x: (order[x["verdict"]], -(x["saving_month"] or 0), -(x["per_day"] or 0)))
    return {"rows": rows, "summary": fulfillment.summary(rows), "params": params, "tariff_day": tday,
            "fbs_share": plan.get("fbs_share"), "has_commissions": bool(comm), "has_tariffs": bool(tariffs)}


@app.get("/api/sellers/{seller_id}/fulfillment", dependencies=[Depends(owner)])
async def fulfillment_view(seller_id: int, session: AsyncSession = Depends(get_session)):
    await seller_or_404(seller_id, session)
    return await _fulfillment(session, seller_id)


class FulfillmentParams(BaseModel):
    fbs_cost_unit: float = Field(0, ge=0, le=10000)
    supply_cost_liter: float = Field(0, ge=0, le=1000)
    wb_cover_days: int = Field(30, ge=7, le=120)


@app.put("/api/sellers/{seller_id}/fulfillment-params", dependencies=[Depends(owner)])
async def fulfillment_params(seller_id: int, body: FulfillmentParams, session: AsyncSession = Depends(get_session)):
    await seller_or_404(seller_id, session)
    rule = await runner.get_rule(session, seller_id)
    for k, v in body.model_dump().items():
        setattr(rule, k, v)
    await session.commit()
    return body.model_dump()


def _fulfillment_compact(f: dict, limit: int = 30) -> dict:
    keep = ("nm_id", "article", "subject", "price", "per_day", "fbs_share", "volume", "volume_source", "stock_wb",
            "stock_mp", "ship_to_wb", "best_okrugs", "fbs_unit", "fbo_unit", "saving_unit", "saving_month", "verdict",
            "why", "parts", "logistics_fact")
    return {"summary": f["summary"], "params": f["params"], "shop_fbs_share_pct": f["fbs_share"],
            "tariff_day": f["tariff_day"], "products": [{k: r.get(k) for k in keep} for r in f["rows"][:limit]]}


async def _brief_data(session, seller_id: int) -> dict:
    fin = await finance_runner.get_report(session, seller_id, 30)
    plan = await _supply_plan(session, seller_id, 30)
    since = (runner.msk_now() - timedelta(days=90)).strftime("%Y-%m-%d")
    events = [as_dict(e) for e in (await session.scalars(select(WbEvent).where(
        WbEvent.seller_id == seller_id, WbEvent.date >= since))).all()]
    t = fin["totals"]
    return {"costs_30d": {**dashboard.revenue_structure(t, fin["shop_costs"]), "ads": t.get("ads"), "ads_gaps": fin["ads_gaps"],
                          "missing_cost_products": len(fin["missing_cost"]), "tax_label": t.get("tax_label")},
            "fulfillment": _fulfillment_compact(await _fulfillment(session, seller_id)),
            "supply": {"orders_incomplete": plan["gaps"], "totals": plan["totals"], "fbs_share": plan.get("fbs_share"),
                       "soon_out": [{k: r[k] for k in ("nm_id", "article", "per_day", "stock_wb", "stock_mp", "days_left",
                                                       "ship_to_wb", "lack")}
                                    for r in plan["products"] if r["days_left"] is not None and r["days_left"] < 14][:20]},
            "wb_changes": wb_news.memory(events, limit=25),
            "sales_factors": factors.compact(await factors_runner.build(session, seller_id), top=15),
            "supply_requests": [{k: r[k] for k in ("okrug", "warehouse", "qty", "items")}
                                for r in await _propose_supply(session, seller_id)]}


async def _make_brief(seller_id: int, user: Optional[str]) -> str:
    async with SessionMaker() as s:
        text = await advisor.brief(await _brief_data(s, seller_id), memory=await _memory_ctx(s, seller_id))
    await _remember(seller_id, "brief", user, "Советы на сводке: склады WB или свой, расходы, риски", text)
    return text


@app.get("/api/sellers/{seller_id}/brief", dependencies=[Depends(owner)])
async def brief_get(seller_id: int, session: AsyncSession = Depends(get_session)):
    row = await session.scalar(select(AiLog).where(AiLog.seller_id == seller_id, AiLog.kind == "brief")
                               .order_by(AiLog.id.desc()).limit(1))
    return {"text": row.answer if row else None, "created_at": row.created_at if row else None,
            "model": row.model if row else None, "ai": bool(settings.llm_api_key)}


@app.post("/api/sellers/{seller_id}/brief", dependencies=[Depends(owner)])
async def brief_make(seller_id: int, user: Principal = Depends(auth), session: AsyncSession = Depends(get_session)):
    await seller_or_404(seller_id, session)
    try:
        return {"text": await _make_brief(seller_id, user.login)}
    except Exception as e:
        raise HTTPException(502, str(e))


async def _daily_briefs():
    """Раз в день, после 8:00 МСК, свежие советы на сводку — если ИИ подключён и сегодня их ещё не было."""
    now = runner.msk_now()
    if not settings.llm_api_key or now.hour < 8:
        return
    start = datetime(now.year, now.month, now.day, tzinfo=runner.MSK).astimezone(timezone.utc)
    async with SessionMaker() as s:
        seller_ids = (await s.scalars(select(Seller.id).where(Seller.platform == "wb", served()))).all()
        done = set((await s.scalars(select(AiLog.seller_id).where(AiLog.kind == "brief", AiLog.created_at >= start))).all())
    for sid in seller_ids:
        if sid not in done:
            try:
                await _make_brief(sid, None)
            except Exception:
                log.exception("советы на сводке, seller %s", sid)


@app.get("/api/sellers/{seller_id}/supply", dependencies=[Depends(auth)])
async def supply_view(seller_id: int, cover: int = 30, session: AsyncSession = Depends(get_session)):
    """План поставок: сколько нужно на cover дней, сколько отгрузить на WB и в какие округа."""
    await seller_or_404(seller_id, session)
    return await _supply_plan(session, seller_id, max(7, min(90, cover)))


@app.post("/api/sellers/{seller_id}/supply-advice", dependencies=[Depends(auth)])
async def supply_advice(seller_id: int, cover: int = 30, user: Principal = Depends(auth),
                        session: AsyncSession = Depends(get_session)):
    await seller_or_404(seller_id, session)
    cover = max(7, min(90, cover))
    reqs = await _propose_supply(session, seller_id)  # менеджер сразу готовит заявки — на подтверждение
    if not user.is_owner:
        reqs = [{**r, "items": _no_saving(r["items"])} for r in reqs]
    try:
        text = await advisor.supply_advice(await _supply_plan(session, seller_id, cover),
                                           memory=await _memory_ctx(session, seller_id, user), requests=reqs)
    except Exception as e:
        raise HTTPException(502, str(e))
    await _remember(seller_id, "supply", user.login, f"Что, сколько и куда везти (запас на {cover} дней)", text)
    return {"text": text}


# ---------- заявки на поставку на склады WB (supply_requests.py) ----------

def _no_saving(items: list[dict]) -> list[dict]:
    """Объяснения заявок без сумм экономии: заявки видит менеджер, деньги — только руководитель."""
    return [{**i, "why": re.sub(r"(склад WB выгоднее своего) на [\d\s]+₽ в месяц", r"\1", i["why"])} if i.get("why") else i
            for i in items]


def _supply_req(r: SupplyRequest, money: bool = True) -> dict:
    d = as_dict(r)
    d["items"] = json.loads(r.items or "[]")
    if not money:
        d["items"] = _no_saving(d["items"])
    d["alternatives"] = json.loads(r.alternatives or "[]")
    d["qty"] = sum(int(i.get("qty") or 0) for i in d["items"])
    return d


async def _propose_supply(session, seller_id: int) -> list[dict]:
    """Новые заявки по плану поставок (запас на wb_cover_days дней) вместо прежних неподтверждённых."""
    rule = await runner.get_rule(session, seller_id)
    plan = await _supply_plan(session, seller_id, rule.wb_cover_days or 30)
    if plan["gaps"]:  # по неполным заказам новые заявки не составляем; прежние не трогаем
        return []
    ful = await _fulfillment(session, seller_id, with_finance=False)
    day = await session.scalar(select(func.max(TariffWarehouse.day)).where(
        TariffWarehouse.seller_id == seller_id, TariffWarehouse.day <= runner.msk_now().date().isoformat()))
    tariffs = [as_dict(t) for t in (await session.scalars(select(TariffWarehouse).where(
        TariffWarehouse.seller_id == seller_id, TariffWarehouse.day == day))).all()] if day else []
    reqs = supply_requests.propose(plan, ful["rows"], tariffs)
    await session.execute(delete(SupplyRequest).where(SupplyRequest.seller_id == seller_id,
                                                      SupplyRequest.status == "proposed", SupplyRequest.source == "ai"))
    for r in reqs:
        session.add(SupplyRequest(seller_id=seller_id, okrug=r["okrug"], warehouse=r["warehouse"], reason=r["reason"],
                                  alternatives=json.dumps(r["alternatives"], ensure_ascii=False),
                                  items=json.dumps(r["items"], ensure_ascii=False), source="ai"))
    await session.commit()
    return reqs


@app.get("/api/sellers/{seller_id}/supply-requests", dependencies=[Depends(auth)])
async def supply_requests_list(seller_id: int, user: Principal = Depends(auth), session: AsyncSession = Depends(get_session)):
    await seller_or_404(seller_id, session)
    rows = (await session.scalars(select(SupplyRequest).where(SupplyRequest.seller_id == seller_id)
                                  .order_by(SupplyRequest.id.desc()).limit(50))).all()
    return {"requests": [_supply_req(r, user.is_owner) for r in rows], "dry_run": settings.dry_run}


@app.post("/api/sellers/{seller_id}/supply-requests/propose", dependencies=[Depends(auth)])
async def supply_requests_propose(seller_id: int, session: AsyncSession = Depends(get_session)):
    """Менеджер составляет заявки по плану поставок. В WB ничего не отправляется."""
    await seller_or_404(seller_id, session)
    reqs = await _propose_supply(session, seller_id)
    return {"count": len(reqs), "qty": sum(r["qty"] for r in reqs)}


class SupplyReqIn(BaseModel):
    warehouse: Optional[str] = Field(None, max_length=120)
    items: list[dict]


async def _open_request(rid: int, session) -> SupplyRequest:
    r = await session.get(SupplyRequest, rid)
    if r is None or r.status != "proposed":
        raise HTTPException(404, "Заявка не найдена или уже обработана")
    return r


@app.put("/api/supply-requests/{rid}", dependencies=[Depends(owner)])
async def supply_request_edit(rid: int, body: SupplyReqIn, session: AsyncSession = Depends(get_session)):
    """Руководитель правит количество и склад перед подтверждением."""
    r = await _open_request(rid, session)
    old = {i["nm_id"]: i for i in json.loads(r.items or "[]")}
    items = []
    for it in body.items:
        nm, qty = int(it.get("nm_id") or 0), int(it.get("qty") or 0)
        if nm in old and qty > 0:
            items.append({**old[nm], "qty": min(qty, 100000)})
    r.items = json.dumps(items, ensure_ascii=False)
    r.warehouse = body.warehouse or r.warehouse
    r.source = "owner"  # правленную руководителем заявку новый расчёт не заменит
    await session.commit()
    return _supply_req(r)


@app.post("/api/supply-requests/{rid}/approve")
async def supply_request_approve(rid: int, user: Principal = Depends(owner), session: AsyncSession = Depends(get_session)):
    """Подтверждение руководителя: создать в кабинете WB черновик поставки с товарами заявки."""
    r = await _open_request(rid, session)
    if settings.dry_run:
        raise HTTPException(409, "Включён DRY_RUN: в WB ничего не отправляется. Поставьте DRY_RUN=false и "
                                 "перезапустите сервис — черновик создастся по этой же заявке.")
    seller = await seller_or_404(r.seller_id, session)
    if seller.halted:
        raise HTTPException(409, "Включён стоп-кран: в WB ничего не отправляется")
    items = json.loads(r.items or "[]")
    products = {p.nm_id: p for p in (await session.scalars(select(Product).where(
        Product.seller_id == r.seller_id, Product.nm_id.in_([i["nm_id"] for i in items])))).all()}
    barcodes = {nm: supply_requests.parse_barcodes(p.barcodes) for nm, p in products.items()}
    client = wb_client.WBClient(decrypt(seller.token_enc), seller.id)
    if any(not barcodes.get(i["nm_id"]) for i in items):  # штрихкодов ещё нет — берём из карточек сейчас
        try:
            cards = await client.cards_dimensions()
        except wb_client.WBError as e:
            raise HTTPException(502, f"Не удалось получить штрихкоды из карточек (категория «Контент»): {e}")
        for i in items:
            barcodes[i["nm_id"]] = barcodes.get(i["nm_id"]) or (cards.get(i["nm_id"]) or {}).get("skus") or []
    rows, missing, warnings = supply_requests.draft_items(items, barcodes)
    if missing or not rows:
        raise HTTPException(409, "Черновик не создан: " + ("; ".join(missing) or "в заявке нет товаров"))
    try:
        draft_id = await client.draft_create()
        bad = await client.draft_add(draft_id, rows)
        if bad:  # WB не добавил ничего: убираем пустой черновик
            await client.draft_delete(draft_id)
            raise wb_client.WBError("WB отклонил штрихкоды: " + "; ".join(
                f"{b.get('sku')} — {(b.get('error') or {}).get('detail') or (b.get('error') or {}).get('title')}" for b in bad))
    except wb_client.WBError as e:
        r.status, r.error = "failed", str(e)[:1000]
        r.decided_by, r.decided_at = user.login, datetime.now(timezone.utc)
        await session.commit()
        raise HTTPException(502, f"WB не принял черновик: {e}")
    r.status, r.draft_id, r.error = "sent", draft_id, "; ".join(warnings) or None
    r.decided_by, r.decided_at = user.login, datetime.now(timezone.utc)
    await audit(session, user, "Черновик поставки создан в WB", f"{draft_id}, {r.okrug}", r.seller_id)
    await session.commit()
    await _remember(r.seller_id, "supply", user.login, f"Руководитель подтвердил заявку на поставку в {r.okrug}",
                    f"Создан черновик поставки в WB {draft_id}: {sum(int(i['qty']) for i in items)} шт., "
                    f"рекомендованный склад {r.warehouse or 'не выбран'}. Позиции: "
                    + ", ".join(f"{i.get('article') or i['nm_id']} — {i['qty']} шт." for i in items))
    return _supply_req(r)


@app.post("/api/supply-requests/{rid}/reject")
async def supply_request_reject(rid: int, user: Principal = Depends(owner), session: AsyncSession = Depends(get_session)):
    r = await _open_request(rid, session)
    r.status, r.decided_by, r.decided_at = "rejected", user.login, datetime.now(timezone.utc)
    await audit(session, user, "Заявка на поставку отклонена", r.okrug or "", r.seller_id)
    await session.commit()
    return _supply_req(r)


# ---------- цены и конкуренты ----------

PRICE_OWNER_ONLY = ("floor", "margin", "margin_now")


async def _pricing(session, seller_id: int) -> dict:
    """Наша цена и СПП за 7 дней, конкуренты, экономика и рекомендация цены по каждому товару."""
    today = runner.msk_now().date()
    since = (today - timedelta(days=6)).isoformat()
    sale_rows = (await session.scalars(select(SaleDay).where(SaleDay.seller_id == seller_id))).all()
    stock_rows = (await session.scalars(select(Stock).where(Stock.seller_id == seller_id))).all()
    info = _product_info(sale_rows, stock_rows)
    price: dict[int, list] = {}
    for r in sale_rows:
        if r.day >= since and r.orders_qty:
            x = price.setdefault(r.nm_id, [0, 0.0])
            x[0] += r.orders_qty
            x[1] += r.orders_sum
    spp_map, subjects = await _spp_now(session, seller_id)
    _, econ_rows = await finance_runner.economics_rows(session, seller_id)
    econ = {r["nm_id"]: r for r in econ_rows}
    tax = (await finance_runner.tax_book(session, seller_id)).at(today.isoformat())
    rule = await runner.get_rule(session, seller_id)
    products = {p.nm_id: p for p in (await session.scalars(select(Product).where(Product.seller_id == seller_id))).all()}
    comps: dict[int, list] = {}
    for c in (await session.scalars(select(Competitor).where(Competitor.seller_id == seller_id)
                                    .order_by(Competitor.site_price))).all():
        ours = products.get(c.nm_id)
        comps.setdefault(c.nm_id, []).append({
            "id": c.id, "comp_nm_id": c.comp_nm_id, "title": c.title, "site_price": c.site_price, "price_at": c.price_at,
            "note": c.note, "pack_qty": c.pack_qty, "source": c.source or "manual",
            # цена конкурента в пересчёте на наше количество в упаковке
            "eq_price": market.equivalent(c.site_price, c.pack_qty, ours.pack_qty if ours else None)})
    out = []
    for nm in sorted(set(price) | set(comps), key=lambda n: -(price.get(n, [0, 0])[1])):
        p, e = products.get(nm), econ.get(nm) or {}
        our = round(price[nm][1] / price[nm][0]) if nm in price else None
        subject = subjects.get(nm)
        econ_in = {"pay_ratio": (e["for_pay_unit"] / e["price"]) if e.get("price") and e.get("for_pay_unit") else None,
                   "wb_costs_unit": e.get("wb_costs_unit"), "cost": p.cost_price if p else None}
        drr = (p.target_drr if p and p.target_drr is not None else e.get("recommended_drr")) or rule.target_drr
        prule = {"strategy": p.price_strategy if p and p.price_strategy else "monitor",
                 "offset_rub": p.price_offset_rub if p else None, "offset_pct": p.price_offset_pct if p else None,
                 "min_margin_pct": p.min_margin_pct if p and p.min_margin_pct is not None else 10.0,
                 "max_price": p.max_price if p else None}
        rec = pricing.recommend(our, spp_map.get(subject), [{"site_price": c["eq_price"]} for c in comps.get(nm, [])],
                                prule, econ_in, tax, drr)
        out.append({"nm_id": nm, "article": (info.get(nm) or {}).get("article"), "abc": (info.get(nm) or {}).get("abc"),
                    "subject": subject, "spp": spp_map.get(subject), "orders_7": price.get(nm, [0])[0],
                    "rule": prule, "drr_target": drr, "competitors": comps.get(nm, []),
                    "pack_qty": p.pack_qty if p else None, **rec})
    return {"strategies": pricing.STRATEGIES, "tax_label": taxes.label(tax), "spp": spp_map, "products": out}


@app.get("/api/sellers/{seller_id}/pricing")
async def pricing_view(seller_id: int, user: Principal = Depends(auth), session: AsyncSession = Depends(get_session)):
    await seller_or_404(seller_id, session)
    out = await _pricing(session, seller_id)
    if not user.is_owner:  # менеджер видит цены и конкурентов, но не маржу и экономическую границу
        for p in out["products"]:
            for k in PRICE_OWNER_ONLY:
                p[k] = None
    return out


class CompetitorIn(BaseModel):
    nm_id: int  # наш товар
    comp: str = Field(min_length=3, max_length=500)  # артикул WB конкурента или ссылка на карточку
    site_price: Optional[float] = Field(default=None, gt=0, le=10_000_000)
    title: Optional[str] = Field(default=None, max_length=300)
    note: Optional[str] = Field(default=None, max_length=500)
    pack_qty: Optional[float] = Field(default=None, gt=0, le=1_000_000)
    source: str = Field(default="manual", pattern="^(manual|ai)$")


def _comp_nm(text_: str) -> int:
    import re
    m = re.search(r"/catalog/(\d{5,12})", text_) or re.fullmatch(r"\s*(\d{5,12})\s*", text_)
    if not m:
        raise HTTPException(422, "Нужен артикул WB (5–12 цифр) или ссылка вида wildberries.ru/catalog/123456/detail.aspx")
    return int(m.group(1))


@app.post("/api/sellers/{seller_id}/competitors", dependencies=[Depends(auth)])
async def add_competitor(seller_id: int, body: CompetitorIn, session: AsyncSession = Depends(get_session)):
    await seller_or_404(seller_id, session)
    comp = _comp_nm(body.comp)
    if comp == body.nm_id:
        raise HTTPException(422, "Это ваш же товар")
    row = await session.scalar(select(Competitor).where(Competitor.seller_id == seller_id, Competitor.nm_id == body.nm_id,
                                                        Competitor.comp_nm_id == comp))
    if row is None:
        row = Competitor(seller_id=seller_id, nm_id=body.nm_id, comp_nm_id=comp)
        session.add(row)
    if body.site_price is not None:
        row.site_price, row.price_at = body.site_price, now()
    row.title = body.title or row.title
    row.note = body.note or row.note
    row.pack_qty = body.pack_qty or row.pack_qty
    row.source = row.source if row.id else body.source
    await session.commit()
    return as_dict(row)


class CompetitorPatch(BaseModel):
    site_price: Optional[float] = Field(default=None, gt=0, le=10_000_000)
    pack_qty: Optional[float] = Field(default=None, gt=0, le=1_000_000)
    title: Optional[str] = Field(default=None, max_length=300)
    note: Optional[str] = Field(default=None, max_length=500)


@app.put("/api/sellers/{seller_id}/competitors/{cid}", dependencies=[Depends(auth)])
async def patch_competitor(seller_id: int, cid: int, body: CompetitorPatch, session: AsyncSession = Depends(get_session)):
    row = await session.get(Competitor, cid)
    if row is None or row.seller_id != seller_id:
        raise HTTPException(404, "Конкурент не найден")
    if body.site_price is not None and body.site_price != row.site_price:
        row.site_price, row.price_at = body.site_price, now()
    if body.title is not None:
        row.title = body.title
    if body.note is not None:
        row.note = body.note
    if body.pack_qty is not None:
        row.pack_qty = body.pack_qty
    await session.commit()
    return as_dict(row)


@app.delete("/api/sellers/{seller_id}/competitors/{cid}", dependencies=[Depends(auth)])
async def delete_competitor(seller_id: int, cid: int, session: AsyncSession = Depends(get_session)):
    row = await session.get(Competitor, cid)
    if row is None or row.seller_id != seller_id:
        raise HTTPException(404, "Конкурент не найден")
    await session.delete(row)
    await session.commit()
    return {"ok": True}


class PriceRuleIn(BaseModel):
    nm_id: int
    strategy: str = Field(pattern="^(monitor|below_min|below_avg|match_min)$")
    offset_rub: Optional[float] = Field(default=None, ge=0, le=100000)
    offset_pct: Optional[float] = Field(default=None, ge=0, le=50)
    min_margin_pct: Optional[float] = Field(default=None, ge=0, le=90)
    max_price: Optional[float] = Field(default=None, gt=0)


@app.put("/api/sellers/{seller_id}/price-rule", dependencies=[Depends(owner)])
async def put_price_rule(seller_id: int, body: PriceRuleIn, session: AsyncSession = Depends(get_session)):
    await seller_or_404(seller_id, session)
    p = await session.scalar(select(Product).where(Product.seller_id == seller_id, Product.nm_id == body.nm_id))
    if p is None:
        p = Product(seller_id=seller_id, nm_id=body.nm_id)
        session.add(p)
    p.price_strategy, p.price_offset_rub, p.price_offset_pct = body.strategy, body.offset_rub, body.offset_pct
    p.min_margin_pct, p.max_price = body.min_margin_pct, body.max_price
    await session.commit()
    return {"ok": True}


# ---------- отзывы, вопросы, чаты ----------

COMM_FIELDS = ("reviews_mode", "reviews_auto_min", "reviews_days", "reply_style", "chat_mode", "autopilot")


@app.get("/api/sellers/{seller_id}/comms", dependencies=[Depends(auth)])
async def comms_view(seller_id: int, status: str = "draft", session: AsyncSession = Depends(get_session)):
    seller = await seller_or_404(seller_id, session)
    from sqlalchemy import func
    counts = dict((await session.execute(select(Review.status, func.count()).where(Review.seller_id == seller_id)
                                         .group_by(Review.status))).all())
    chat_counts = dict((await session.execute(select(Chat.status, func.count()).where(Chat.seller_id == seller_id)
                                              .group_by(Chat.status))).all())
    q = select(Review).where(Review.seller_id == seller_id)
    if status != "all":
        q = q.where(Review.status == status)
    reviews = (await session.scalars(q.order_by(Review.needs_human.desc(), Review.created.desc()).limit(100))).all()
    fresh = int((datetime.now(timezone.utc).timestamp() - 14 * 86400) * 1000)
    cq = select(Chat).where(Chat.seller_id == seller_id, Chat.last_ts >= fresh)
    if status != "all":
        cq = cq.where(Chat.status == status)
    chats = (await session.scalars(cq.order_by(Chat.last_ts.desc()).limit(60))).all()
    out_chats = []
    for c in chats:
        msgs = (await session.scalars(select(ChatMessage).where(ChatMessage.seller_id == seller_id, ChatMessage.chat_id == c.chat_id)
                                      .order_by(ChatMessage.ts.desc()).limit(6))).all()[::-1]
        out_chats.append({**as_dict(c, skip=("reply_sign",)), "messages": [as_dict(m) for m in msgs]})
    positive = (await session.execute(select(func.count()).where(
        Review.seller_id == seller_id, Review.kind == "review", Review.rating >= 4,
        Review.status.in_(("new", "draft")), Review.needs_human.is_(False)))).scalar()
    return {"settings": {k: getattr(seller, k) for k in COMM_FIELDS}, "modes": comms.MODES, "dry_run": settings.dry_run,
            "positive_ready": positive,
            "counts": counts, "chat_counts": chat_counts, "reviews": [as_dict(r) for r in reviews], "chats": out_chats}


@app.post("/api/sellers/{seller_id}/comms/sync", dependencies=[Depends(auth)])
async def comms_sync(seller_id: int, session: AsyncSession = Depends(get_session)):
    seller = wb_only(await seller_or_404(seller_id, session))
    if comms_runner.LOCK.locked():
        raise HTTPException(409, "Обработка отзывов и чатов уже идёт — подождите пару минут")
    async with comms_runner.LOCK:
        return await comms_runner.run(session, seller)


class BulkIn(BaseModel):
    min_rating: int = Field(default=4, ge=1, le=5)


_bulk_tasks: dict[int, asyncio.Task] = {}


async def _queue_worker(seller_id: int):
    """Отправка очереди ответов до конца: запрет WB — ждём его окончания, сбой сети (сон ноутбука) — ждём и повторяем."""
    deadline = time.time() + 3 * 86400
    while time.time() < deadline:
        try:
            # замок отзывов — только на одну отправку: пауза между ответами идёт без него
            async with comms_runner.LOCK, SessionMaker() as s:
                sel = await s.get(Seller, seller_id)
                if sel is None or sel.halted:  # стоп-кран: очередь продолжится, когда его снимут
                    return
                client = comms_runner.CommClient(decrypt(sel.token_enc))
                await comms_runner.send_queue(s, sel, client, limit=1)
                left = (await s.execute(select(func.count()).where(Review.seller_id == seller_id, Review.status == "queued"))).scalar()
            if not left:
                return
            await asyncio.sleep(comms_runner.SEND_GAP["sec"])
        except comms_runner.RateLimited as e:
            log.warning("очередь ответов, seller %s: %s", seller_id, e)
            await asyncio.sleep(max(wb_client._blocked.get((client._key, "feedbacks"), 0) - time.time(), 0) + 15)
        except Exception:
            log.exception("очередь ответов, seller %s — повтор через 2 мин", seller_id)
            await asyncio.sleep(120)


def _start_queue(seller_id: int):
    t = _bulk_tasks.get(seller_id)
    if not (t and not t.done()):
        _bulk_tasks[seller_id] = asyncio.create_task(_queue_worker(seller_id))


@app.post("/api/sellers/{seller_id}/reviews/answer-positive")
async def answer_positive(seller_id: int, body: BulkIn, user: Principal = Depends(owner), session: AsyncSession = Depends(get_session)):
    """Кнопка «Ответить на все 4–5★»: ставит в очередь отзывы с такой оценкой без пометки «нужен человек»
    (новые и черновики); отправка идёт сразу в фоне и продолжается в цикле — по одному, в лимитах WB."""
    seller = await seller_or_404(seller_id, session)
    rows = (await session.scalars(select(Review).where(
        Review.seller_id == seller_id, Review.kind == "review", Review.rating >= body.min_rating,
        Review.status.in_(("new", "draft")), Review.needs_human.is_(False)))).all()
    for r in rows:
        r.status, r.note = "queued", None
    await audit(session, user, f"Ответить на все {body.min_rating}–5★", f"в очередь: {len(rows)}", seller_id)
    await session.commit()
    queued = (await session.execute(select(func.count()).where(Review.seller_id == seller_id, Review.status == "queued"))).scalar()
    if not settings.dry_run and queued:
        _start_queue(seller_id)
    return {"queued": queued, "dry_run": settings.dry_run}


class DraftIn(BaseModel):
    draft: str = Field(min_length=2, max_length=5000)


async def _review(rid: int, session) -> Review:
    r = await session.get(Review, rid)
    if r is None:
        raise HTTPException(404, "Отзыв не найден")
    return r


async def _chat_row(cid: int, session) -> Chat:
    c = await session.get(Chat, cid)
    if c is None:
        raise HTTPException(404, "Чат не найден")
    return c


def _who(user: Principal) -> str:
    return (user.login or "пользователь")[:20]


@app.put("/api/reviews/{rid}", dependencies=[Depends(auth)])
async def edit_review(rid: int, body: DraftIn, session: AsyncSession = Depends(get_session)):
    r = await _review(rid, session)
    r.draft, r.status = body.draft.strip(), "draft" if r.status != "sent" else r.status
    await session.commit()
    return as_dict(r)


@app.post("/api/reviews/{rid}/{action}")
async def review_action(rid: int, action: str, user: Principal = Depends(auth), session: AsyncSession = Depends(get_session)):
    r = await _review(rid, session)
    seller = await seller_or_404(r.seller_id, session)
    if action == "skip":
        r.status = "skipped"
    elif action == "redraft":
        await comms_runner.draft_review(session, seller, r)
    elif action == "send":
        try:
            await comms_runner.send_review(session, comms_runner.CommClient(decrypt(seller.token_enc)), r, _who(user))
        except PermissionError as e:
            raise HTTPException(409, str(e))
        except (ValueError, RuntimeError) as e:
            raise HTTPException(422 if isinstance(e, ValueError) else 502, str(e))
    else:
        raise HTTPException(404, "Неизвестное действие")
    await session.commit()
    return as_dict(r)


@app.put("/api/chats/{cid}", dependencies=[Depends(auth)])
async def edit_chat(cid: int, body: DraftIn, session: AsyncSession = Depends(get_session)):
    c = await _chat_row(cid, session)
    if len(body.draft) > comms.CHAT_MAX:
        raise HTTPException(422, f"Сообщение в чат — до {comms.CHAT_MAX} символов")
    c.draft, c.status, c.draft_for_ts = body.draft.strip(), "draft", c.last_ts
    await session.commit()
    return as_dict(c, skip=("reply_sign",))


@app.post("/api/chats/{cid}/{action}")
async def chat_action(cid: int, action: str, user: Principal = Depends(auth), session: AsyncSession = Depends(get_session)):
    c = await _chat_row(cid, session)
    seller = await seller_or_404(c.seller_id, session)
    if action == "skip":
        c.status = "skipped"
    elif action == "redraft":
        await comms_runner.draft_chat(session, seller, c)
    elif action == "send":
        try:
            await comms_runner.send_chat(session, comms_runner.CommClient(decrypt(seller.token_enc)), c, _who(user))
        except PermissionError as e:
            raise HTTPException(409, str(e))
        except (ValueError, RuntimeError) as e:
            raise HTTPException(422 if isinstance(e, ValueError) else 502, str(e))
    else:
        raise HTTPException(404, "Неизвестное действие")
    await session.commit()
    return as_dict(c, skip=("reply_sign",))


# ---------- подбор конкурентов ИИ по выдаче WB из браузера владельца ----------

_cards: dict[tuple, tuple] = {}  # (seller, nm) -> (когда, карточка) — API «Контент» не дёргаем чаще раза в сутки


async def _our_card(session, seller: Seller, nm_id: int) -> dict:
    """Наш товар для ИИ: карточка из API «Контент» (если есть доступ) или название из воронки; цена на сайте за 7 дней."""
    key = (seller.id, nm_id)
    hit = _cards.get(key)
    if hit is None or (now() - hit[0]).total_seconds() > 86400:
        try:
            hit = (now(), await wb_client.card(decrypt(seller.token_enc), nm_id))
        except Exception:
            hit = (now(), None)
        _cards[key] = hit
    st = await session.scalar(select(Stock).where(Stock.seller_id == seller.id, Stock.nm_id == nm_id))
    p = await session.scalar(select(Product).where(Product.seller_id == seller.id, Product.nm_id == nm_id))
    since = (runner.msk_now().date() - timedelta(days=6)).isoformat()
    rows = (await session.scalars(select(SaleDay).where(SaleDay.seller_id == seller.id, SaleDay.nm_id == nm_id,
                                                        SaleDay.day >= since))).all()
    qty = sum(r.orders_qty or 0 for r in rows)
    paid = sum(r.buyer_sum or 0 for r in rows)
    out = {"nm": nm_id, "article": (st.article if st else None) or next((r.article for r in rows if r.article), None),
           "title": st.title if st else None, "subject": (st.subject if st else None) or next((r.subject for r in rows if r.subject), None),
           "site_price": round(paid / qty) if qty and paid else None, "pack_qty": p.pack_qty if p else None,
           "card": hit[1], "card_note": None if hit[1] else "нет доступа к API «Контент»: только название и артикул"}
    return out


async def _save_pack_qty(session, seller_id: int, nm_id: int, qty) -> None:
    try:
        qty = float(qty)
    except (TypeError, ValueError):
        return
    if not 0 < qty <= 1_000_000:
        return
    p = await session.scalar(select(Product).where(Product.seller_id == seller_id, Product.nm_id == nm_id))
    if p is None:
        p = Product(seller_id=seller_id, nm_id=nm_id)
        session.add(p)
    if not p.pack_qty:
        p.pack_qty = qty
        await session.commit()


class NmIn(BaseModel):
    nm_id: int


@app.post("/api/sellers/{seller_id}/competitor-queries", dependencies=[Depends(auth)])
async def competitor_queries(seller_id: int, body: NmIn, session: AsyncSession = Depends(get_session)):
    """ИИ составляет поисковые запросы WB и признаки аналога; ссылки открывает владелец у себя в браузере."""
    seller = wb_only(await seller_or_404(seller_id, session))
    our = await _our_card(session, seller, body.nm_id)
    try:
        r = await advisor.competitor_queries(our)
    except Exception as e:
        raise HTTPException(502, str(e))
    await _save_pack_qty(session, seller_id, body.nm_id, r.get("our_pack_qty"))
    qs = [str(q)[:200] for q in (r.get("queries") or []) if str(q).strip()][:6]
    return {"our": our, "features": [str(f)[:200] for f in (r.get("features") or [])][:8],
            "our_pack_qty": r.get("our_pack_qty"), "queries": [{"q": q, "url": market.search_url(q)} for q in qs]}


class CaptureIn(BaseModel):
    nm_id: Optional[int] = None  # для какого нашего товара подбираем; без него — только обновить цены известных
    url: str = Field(default="", max_length=2000)
    items: list = Field(max_length=market.MAX_ITEMS * 2)


@app.post("/api/sellers/{seller_id}/market-capture", dependencies=[Depends(auth)])
async def market_capture(seller_id: int, body: CaptureIn, session: AsyncSession = Depends(get_session)):
    """Снимок страницы WB, который владелец отправил закладкой из своего браузера.
    1) Обновляет цены уже добавленных конкурентов, если они есть на странице.
    2) Для выбранного товара ИИ отбирает аналоги среди остальных карточек; цены и цену за штуку считает код."""
    seller = wb_only(await seller_or_404(seller_id, session))
    items = market.clean_items(body.items)
    if not items:
        raise HTTPException(422, "На странице не нашлось карточек WB")
    prices = {i["nm"]: market.site_price(i["text"]) for i in items}
    updated = 0
    known = (await session.scalars(select(Competitor).where(Competitor.seller_id == seller_id,
                                                            Competitor.comp_nm_id.in_(list(prices))))).all()
    for c in known:
        v = prices.get(c.comp_nm_id)
        if v and v != c.site_price:
            c.site_price, c.price_at = v, now()
            updated += 1
        elif v:
            c.price_at = now()  # цена подтверждена свежей
    await session.commit()
    out = {"items": len(items), "updated": updated, "query": market.query_from_url(body.url), "candidates": []}
    if not body.nm_id:
        return out
    own = {s.nm_id for s in (await session.scalars(select(Stock).where(Stock.seller_id == seller_id))).all()}
    own |= {nm for nm in (await session.scalars(select(SaleDay.nm_id).where(SaleDay.seller_id == seller_id).distinct())).all()}
    have = {c.comp_nm_id for c in known if c.nm_id == body.nm_id}
    pool = [i for i in items if i["nm"] not in own and i["nm"] not in have and prices.get(i["nm"])][:120]
    if not pool:
        out["note"] = "Новых карточек с ценой нет: все уже в конкурентах или это ваши товары"
        return out
    our = await _our_card(session, seller, body.nm_id)
    try:
        ai = await advisor.match_competitors(our, pool)
    except Exception as e:
        raise HTTPException(502, str(e))
    await _save_pack_qty(session, seller_id, body.nm_id, ai.get("our_pack_qty"))
    our_qty = our.get("pack_qty") or ai.get("our_pack_qty")
    verdict = {}
    for v in ai.get("items") or []:
        try:
            verdict[int(v.get("nm"))] = v
        except (TypeError, ValueError):
            continue
    for i in pool:
        v = verdict.get(i["nm"], {})
        q = v.get("pack_qty") if isinstance(v.get("pack_qty"), (int, float)) and v.get("pack_qty") > 0 else None
        price = prices[i["nm"]]
        out["candidates"].append({"nm": i["nm"], "title": str(v.get("title") or i["text"][:80])[:120], "site_price": price,
                                  "pack_qty": q, "unit_price": market.per_unit(price, q),
                                  "eq_price": market.equivalent(price, q, our_qty), "analog": bool(v.get("analog")),
                                  "score": v.get("score") if isinstance(v.get("score"), (int, float)) else None,
                                  "reason": str(v.get("reason") or "")[:200]})
    out["candidates"].sort(key=lambda c: (not c["analog"], -(c["score"] or 0)))
    out["our"] = {k: our.get(k) for k in ("nm", "article", "title", "site_price")}
    out["our_pack_qty"] = our_qty
    out["our_unit_price"] = market.per_unit(our.get("site_price"), our_qty)
    return out


@app.post("/api/sellers/{seller_id}/pricing-advice", dependencies=[Depends(owner)])
async def pricing_advice(seller_id: int, user: Principal = Depends(auth), session: AsyncSession = Depends(get_session)):
    await seller_or_404(seller_id, session)
    try:
        text = await advisor.pricing_advice(await _pricing(session, seller_id), memory=await _memory_ctx(session, seller_id))
    except Exception as e:
        raise HTTPException(502, str(e))
    await _remember(seller_id, "pricing", user.login, "Совет по ценам относительно конкурентов", text)
    return {"text": text}


@app.post("/api/sellers/{seller_id}/drr-advice")
async def drr_advice(seller_id: int, user: Principal = Depends(owner), session: AsyncSession = Depends(get_session)):
    """ИИ-менеджер предлагает цели ДРР по товарам на основе посчитанной юнит-экономики."""
    await seller_or_404(seller_id, session)
    meta, rows = await finance_runner.economics_rows(session, seller_id)
    spp_map, subjects = await _spp_now(session, seller_id)
    for r in rows:
        r["subject"] = subjects.get(r["nm_id"])
        r["spp"] = spp_map.get(r["subject"])
    try:
        text = await advisor.drr_advice(rows, meta["profit_share"], memory=await _memory_ctx(session, seller_id))
    except Exception as e:
        raise HTTPException(502, str(e))
    await _remember(seller_id, "drr", user.login, "Цели ДРР по товарам", text)
    return {"text": text}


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


@app.post("/api/decisions/{decision_id}/apply")
async def apply(decision_id: int, user: Principal = Depends(owner), session: AsyncSession = Depends(get_session)):
    if settings.dry_run:
        raise HTTPException(409, "Включён DRY_RUN: ставки в WB не отправляются. "
                                 "Поставьте DRY_RUN=false и перезапустите сервис.")
    async with runner.LOCK:  # не пересекаться с циклом ставок
        d = await _proposed(decision_id, session)
        seller = await seller_or_404(d.seller_id, session)
        if seller.halted:
            raise HTTPException(409, "Включён стоп-кран: в WB ничего не отправляется")
        it = await session.scalar(select(Item).where(Item.seller_id == d.seller_id, Item.advert_id == d.advert_id,
                                                     Item.nm_id == d.nm_id, Item.placement == d.placement))
        if it is None or abs((it.bid or 0) - (d.old_bid or 0)) >= 0.005:
            d.status = "rejected"
            await session.commit()
            raise HTTPException(409, "Ставка в WB уже другая, чем в совете: совет устарел. Обновите данные.")
        await runner.apply_decision(session, seller, d, user=user.login)
        await audit(session, user, "Ставка применена", f"кампания {d.advert_id}, товар {d.nm_id}, {d.placement}: "
                    f"{d.old_bid:g} → {d.new_bid:g} ₽ ({d.status})", d.seller_id)
        await session.commit()
    return as_dict(d)


@app.post("/api/decisions/{decision_id}/reject", dependencies=[Depends(auth)])
async def reject(decision_id: int, session: AsyncSession = Depends(get_session)):
    d = await _proposed(decision_id, session)
    d.status = "rejected"
    await session.commit()
    return as_dict(d)


@app.post("/api/sellers/{seller_id}/advice", dependencies=[Depends(auth)])
async def advice(seller_id: int, user: Principal = Depends(auth), session: AsyncSession = Depends(get_session)):
    await seller_or_404(seller_id, session)
    rule = as_dict(await runner.get_rule(session, seller_id))
    its = [_item_row(i) for i in (await session.scalars(
        select(Item).where(Item.seller_id == seller_id).order_by(Item.spend.desc()))).all()]
    decs = [as_dict(d) for d in (await session.scalars(
        select(Decision).where(Decision.seller_id == seller_id, Decision.status == "proposed"))).all()]
    try:
        text = await advisor.advise(its, decs, rule, memory=await _memory_ctx(session, seller_id, user))
    except Exception as e:
        raise HTTPException(502, str(e))
    await _remember(seller_id, "ads", user.login, "Разбор рекламы: что работает, что сливает бюджет", text)
    return {"text": text}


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


@app.post("/api/cluster-actions/{action_id}/apply")
async def apply_cluster_action(action_id: int, user: Principal = Depends(owner), session: AsyncSession = Depends(get_session)):
    a = await _proposed_action(action_id, session)
    if a.kind != "exclude":
        raise HTTPException(409, "Ставки по кластерам пока только совет: единицы ставки в методе WB "
                                 "не сверены. Поменяйте ставку в кабинете WB вручную.")
    if settings.dry_run:
        raise HTTPException(409, "Включён DRY_RUN: изменения в WB не отправляются. "
                                 "Поставьте DRY_RUN=false и перезапустите сервис.")
    seller = await seller_or_404(a.seller_id, session)
    if seller.halted:
        raise HTTPException(409, "Включён стоп-кран: в WB ничего не отправляется")
    async with runner.LOCK:
        await cluster_runner.apply_exclusion(session, seller, a)
    await audit(session, user, "Кластер исключён", f"кампания {a.advert_id}, товар {a.nm_id}", a.seller_id)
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


# ---------- долгая память ИИ-менеджера (не зависит от модели) ----------

async def _memory_rows(session, seller_id: int, user, limit: int) -> tuple[list, list]:
    """Память и журнал ИИ с учётом роли. Руководитель говорит с ИИ о прибыли и себестоимости, поэтому менеджер
    видит (и его чат получает) только свои разговоры, записи владельца и выводы, не взятые из чужих разговоров."""
    notes = (await session.scalars(select(MemoryNote).where(MemoryNote.seller_id == seller_id)
                                   .order_by(MemoryNote.pinned.desc(), MemoryNote.id.desc()))).all()
    q = select(AiLog).where(AiLog.seller_id == seller_id)
    if user is not None and not user.is_owner:
        q = q.where(AiLog.user == user.login)
        own = set((await session.scalars(select(AiLog.id).where(AiLog.seller_id == seller_id, AiLog.user == user.login))).all())
        notes = [n for n in notes if n.log_id is None or n.log_id in own]
    return notes, (await session.scalars(q.order_by(AiLog.id.desc()).limit(limit))).all()


async def _memory_ctx(session, seller_id: int, user=None) -> dict:
    """user=None — работает сам сервис или руководитель: память целиком."""
    notes, logs = await _memory_rows(session, seller_id, user, memory.MAX_LOG)
    notes, logs = [as_dict(n) for n in notes], [as_dict(x) for x in logs]
    return memory.context(notes, logs)


_extract_tasks: set = set()


async def _remember(seller_id: int, kind: str, user: Optional[str], question: str, answer: str) -> None:
    """Записать в журнал, что сделал ИИ, и в фоне вынести из этого долгие факты и решения в память."""
    async with SessionMaker() as s:
        log_row = AiLog(seller_id=seller_id, kind=kind, user=user, question=question[:8000], answer=answer[:20000],
                        model=memory.model_name())
        s.add(log_row)
        await s.commit()
        log_id = log_row.id

    async def job():
        try:
            async with SessionMaker() as s:
                existing = [n.text for n in (await s.scalars(select(MemoryNote).where(MemoryNote.seller_id == seller_id))).all()]
                for n in await memory.extract(existing, kind, question, answer, model=settings.llm_fast_model):
                    s.add(MemoryNote(seller_id=seller_id, source="ai", log_id=log_id, **n))
                await s.commit()
        except Exception:
            log.exception("память менеджера: не удалось вынести записи")
    t = asyncio.create_task(job())
    _extract_tasks.add(t)
    t.add_done_callback(_extract_tasks.discard)


class NoteIn(BaseModel):
    kind: str = Field("fact", pattern="^(fact|decision|rule|lesson)$")
    text: str = Field(min_length=3, max_length=1000)
    nm_id: Optional[int] = None
    pinned: bool = False


@app.get("/api/sellers/{seller_id}/memory", dependencies=[Depends(auth)])
async def memory_list(seller_id: int, user: Principal = Depends(auth), session: AsyncSession = Depends(get_session)):
    await seller_or_404(seller_id, session)
    notes, logs = await _memory_rows(session, seller_id, user, 50)
    return {"notes": [as_dict(n) for n in notes], "log": [as_dict(l) for l in logs], "kinds": memory.KINDS,
            "sources": memory.SOURCES, "log_kinds": memory.KIND_LABELS, "model": memory.model_name()}


@app.post("/api/sellers/{seller_id}/memory", dependencies=[Depends(owner)])
async def memory_add(seller_id: int, body: NoteIn, session: AsyncSession = Depends(get_session)):
    await seller_or_404(seller_id, session)
    n = MemoryNote(seller_id=seller_id, source="owner", **body.model_dump())
    session.add(n)
    await session.commit()
    return as_dict(n)


@app.put("/api/sellers/{seller_id}/memory/{note_id}", dependencies=[Depends(owner)])
async def memory_edit(seller_id: int, note_id: int, body: NoteIn, session: AsyncSession = Depends(get_session)):
    n = await session.get(MemoryNote, note_id)
    if n is None or n.seller_id != seller_id:
        raise HTTPException(404, "Запись не найдена")
    for k, v in body.model_dump().items():
        setattr(n, k, v)
    await session.commit()
    return as_dict(n)


@app.delete("/api/sellers/{seller_id}/memory/{note_id}", dependencies=[Depends(owner)])
async def memory_delete(seller_id: int, note_id: int, session: AsyncSession = Depends(get_session)):
    n = await session.get(MemoryNote, note_id)
    if n is None or n.seller_id != seller_id:
        raise HTTPException(404, "Запись не найдена")
    await session.delete(n)
    await session.commit()
    return {"ok": True}


@app.get("/api/sellers/{seller_id}/memory/export", dependencies=[Depends(owner)])
async def memory_export(seller_id: int, format: str = "json", session: AsyncSession = Depends(get_session)):
    """Файл памяти для переноса или для любой другой модели: JSON (загружается обратно) или Markdown (досье)."""
    seller = await seller_or_404(seller_id, session)
    notes = [as_dict(n) for n in (await session.scalars(select(MemoryNote).where(MemoryNote.seller_id == seller_id)
                                                         .order_by(MemoryNote.pinned.desc(), MemoryNote.id))).all()]
    logs = [as_dict(l) for l in (await session.scalars(select(AiLog).where(AiLog.seller_id == seller_id)
                                                        .order_by(AiLog.id.desc()).limit(500))).all()]
    since = (runner.msk_now() - timedelta(days=90)).strftime("%Y-%m-%d")
    changes = wb_news.memory([as_dict(e) for e in (await session.scalars(select(WbEvent).where(
        WbEvent.seller_id == seller_id, WbEvent.date >= since))).all()])
    day = runner.msk_now().strftime("%Y-%m-%d")
    if format == "md":
        body = memory.export_markdown(seller.name, notes, logs, changes)
        return Response(body, media_type="text/markdown; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="memory-{seller_id}-{day}.md"'})
    import json as _json
    body = _json.dumps(memory.export_json(seller.name, notes, logs, changes), ensure_ascii=False, indent=1)
    return Response(body, media_type="application/json",
                    headers={"Content-Disposition": f'attachment; filename="memory-{seller_id}-{day}.json"'})


@app.post("/api/sellers/{seller_id}/memory/import", dependencies=[Depends(owner)])
async def memory_import(seller_id: int, file: UploadFile = File(...), session: AsyncSession = Depends(get_session)):
    await seller_or_404(seller_id, session)
    import json as _json
    try:
        data = _json.loads((await file.read()).decode("utf-8"))
        existing = [n.text for n in (await session.scalars(select(MemoryNote).where(MemoryNote.seller_id == seller_id))).all()]
        new = memory.import_notes(data, existing)
    except (ValueError, UnicodeDecodeError) as e:
        raise HTTPException(400, f"Не удалось прочитать файл памяти: {e}")
    for n in new:
        session.add(MemoryNote(seller_id=seller_id, **n))
    await session.commit()
    return {"added": len(new)}


@app.get("/api/sellers/{seller_id}/manager/history", dependencies=[Depends(auth)])
async def manager_history(seller_id: int, user: Principal = Depends(auth), session: AsyncSession = Depends(get_session)):
    """Последние разговоры этого пользователя с менеджером — чтобы чат не пропадал при перезагрузке."""
    rows = (await session.scalars(select(AiLog).where(AiLog.seller_id == seller_id, AiLog.kind == "chat",
                                                      AiLog.user == user.login).order_by(AiLog.id.desc()).limit(15))).all()
    out = []
    for r in reversed(rows):
        out += [{"role": "user", "content": r.question}, {"role": "assistant", "content": r.answer}]
    return out


@app.post("/api/sellers/{seller_id}/manager")
async def manager_chat(seller_id: int, body: ChatIn, user: Principal = Depends(auth),
                       session: AsyncSession = Depends(get_session)):
    await seller_or_404(seller_id, session)
    digest = await sales_runner.get_digest(session, seller_id)
    plan = await _supply_plan(session, seller_id, 30)
    spp_map, _ = await _spp_now(session, seller_id)
    digest["spp_by_category_7d"] = spp_map
    digest["supply_30d"] = {"orders_incomplete": plan["gaps"], "fbs_share": plan["fbs_share"], "shop_okrugs": plan["shop_okrugs"], "totals": plan["totals"],
                            "products": [{k: r[k] for k in ("nm_id", "article", "abc", "per_day", "stock_wb", "stock_mp",
                                                            "days_left", "ship_to_wb", "lack", "split")}
                                         for r in plan["products"][:60]]}
    since = (runner.msk_now() - timedelta(days=90)).strftime("%Y-%m-%d")
    events = [as_dict(e) for e in (await session.scalars(select(WbEvent).where(
        WbEvent.seller_id == seller_id, WbEvent.date >= since))).all()
        if user.is_owner or e.kind != "penalty"]
    digest["wb_changes_90d"] = wb_news.memory(events)
    digest["sales_factors"] = factors.compact(await factors_runner.build(session, seller_id))
    if user.is_owner:  # руководителю менеджер отчитывается и по деньгам
        fin = await finance_runner.get_report(session, seller_id, 30)
        keep = ("nm_id", "article", "net_qty", "revenue", "for_pay", "wb_fee_pct", "commission_pct", "spp_pct", "cost_missing",
                "logistics", "rebill", "storage", "penalty", "ads", "cost_price", "profit", "profit_per_unit",
                "margin_pct", "abc_revenue", "abc_profit")
        digest["fulfillment"] = _fulfillment_compact(await _fulfillment(session, seller_id), limit=40)
        digest["finance_30d"] = {"ads_gaps": fin["ads_gaps"], "period": fin["period"], "totals": fin["totals"], "shop_costs": fin["shop_costs"],
                                 "missing_cost": fin["missing_cost"],
                                 "products": [{k: p[k] for k in keep} for p in fin["products"][:150]]}
    digest["memory"] = await _memory_ctx(session, seller_id, user)
    await session.commit()  # пока ждём ИИ, база не заперта для других аккаунтов
    try:
        text = await manager.reply(digest, body.messages)
    except Exception as e:
        raise HTTPException(502, str(e))
    question = next((str(m.get("content") or "") for m in reversed(body.messages) if m.get("role") == "user"), "")
    await _remember(seller_id, "chat", user.login, question, text)
    return {"text": text}


# ---------- изменения WB: новости, уведомления, тарифы, комиссии, замеры ----------

@app.get("/api/sellers/{seller_id}/wb-events")
async def wb_events(seller_id: int, kind: str = "", important: bool = False, user: Principal = Depends(auth),
                    session: AsyncSession = Depends(get_session)):
    await seller_or_404(seller_id, session)
    q = select(WbEvent).where(WbEvent.seller_id == seller_id)
    if kind:
        q = q.where(WbEvent.kind == kind)
    if important:
        q = q.where(WbEvent.importance >= 2, WbEvent.relevant.is_not(False))
    else:
        q = q.where(WbEvent.importance >= 1)  # шум (новые заказы и т. п.) не показываем
    if not user.is_owner:  # суммы штрафов — финансы
        q = q.where(WbEvent.kind != "penalty")
    rows = (await session.scalars(q.order_by(WbEvent.date.desc()).limit(300))).all()
    pending = await session.scalar(select(func.count(WbEvent.id)).where(
        WbEvent.seller_id == seller_id, WbEvent.analyzed.is_(False)))
    return {"events": [as_dict(r) for r in rows], "pending": pending, "ai": bool(settings.llm_api_key),
            "errors": {news_runner.SOURCE_NAMES.get(k, k): v for k, v in news_runner.status.get(seller_id, {}).items()},
            "kinds": wb_news.KIND_NAMES, "importance": wb_news.IMPORTANCE}


_wb_sync_tasks: dict[int, asyncio.Task] = {}


@app.post("/api/sellers/{seller_id}/wb-events/sync", dependencies=[Depends(owner)])
async def wb_events_sync(seller_id: int, session: AsyncSession = Depends(get_session)):
    """Собрать изменения WB сейчас, в фоне: у WB лимит 1 запрос в минуту на источник, это несколько минут."""
    wb_only(await seller_or_404(seller_id, session))
    task = _wb_sync_tasks.get(seller_id)
    if task and not task.done():
        return {"started": False, "text": "Сбор уже идёт — обновите страницу через пару минут"}

    async def job():
        async with SessionMaker() as s:
            seller = await s.get(Seller, seller_id)
            try:
                await news_runner.sync_seller(s, seller, force=True)
            except Exception:
                log.exception("сбор изменений WB")
    _wb_sync_tasks[seller_id] = asyncio.create_task(job())
    return {"started": True, "text": "Сбор запущен: займёт 3–5 минут, обновите страницу позже"}


@app.get("/api/sellers/{seller_id}/factors", dependencies=[Depends(auth)])
async def factors_view(seller_id: int, user: Principal = Depends(auth), session: AsyncSession = Depends(get_session)):
    """Что влияет на продажи: факторы внутри товаров, связь между товарами, проблемы товаров, выводы ИИ."""
    await seller_or_404(seller_id, session)
    rep = await factors_runner.build(session, seller_id)
    st = news_runner.status.get(seller_id, {})
    rep["errors"] = {news_runner.SOURCE_NAMES[k]: v for k, v in st.items() if k in ("ratings", "search", "learn")}
    rep["ai"] = bool(settings.llm_api_key)
    notes, _ = await _memory_rows(session, seller_id, user, 0)  # менеджеру — без выводов из разговоров владельца
    rep["lessons"] = [as_dict(n) for n in sorted(notes, key=lambda n: -n.id) if n.kind == "lesson"]
    if not user.is_owner:
        rep["learned"] = None  # текст выводов составлен по всей памяти, включая деньги
    return rep


@app.post("/api/sellers/{seller_id}/factors/learn", dependencies=[Depends(owner)])
async def factors_learn(seller_id: int, session: AsyncSession = Depends(get_session)):
    """Выводы ИИ сейчас, не дожидаясь недели: текст в журнал, выводы — в долгую память."""
    await seller_or_404(seller_id, session)
    if not settings.llm_api_key:
        raise HTTPException(400, "ИИ не подключён: задайте LLM_API_KEY")
    try:
        return await factors_runner.learn(session, seller_id, await _memory_ctx(session, seller_id))
    except RuntimeError as e:
        raise HTTPException(502, str(e))


@app.get("/api/sellers/{seller_id}/tariffs")
async def wb_tariffs(seller_id: int, user: Principal = Depends(auth), session: AsyncSession = Depends(get_session)):
    """Тарифы коробов по складам (сегодня и объявленные), изменение к прошлому снимку, комиссии наших категорий, замеры."""
    await seller_or_404(seller_id, session)
    today = runner.msk_now().date().isoformat()
    days = sorted((await session.scalars(select(TariffWarehouse.day).where(
        TariffWarehouse.seller_id == seller_id).distinct())).all())
    cur = max((d for d in days if d <= today), default=None)
    prev = max((d for d in days if cur and d < cur), default=None)
    nxt = min((d for d in days if d > today), default=None)

    async def snap(day):
        return {r["warehouse"]: r for r in await news_runner._snapshot(session, seller_id, day)} if day else {}
    c, p, n = await snap(cur), await snap(prev), await snap(nxt)
    fields = ("delivery_base", "delivery_liter", "delivery_coef", "fbs_base", "fbs_liter", "fbs_coef",
              "storage_base", "storage_liter", "storage_coef")
    whs = [{"warehouse": w, "geo": r.get("geo"), **{f: r.get(f) for f in fields},
            "prev": {f: p[w].get(f) for f in fields} if w in p else None,
            "next": {f: n[w].get(f) for f in fields} if w in n else None} for w, r in c.items()]
    whs.sort(key=lambda r: (r["fbs_coef"] is None, r["warehouse"]))
    ours = await news_runner.our_subjects(session, seller_id)
    comm = {r.subject: as_dict(r) for r in (await session.scalars(select(CommissionRate).where(
        CommissionRate.seller_id == seller_id, CommissionRate.subject.in_(ours or [""])))).all()}
    meas = []
    for m in (await session.scalars(select(Measurement).where(Measurement.seller_id == seller_id)
                                    .order_by(Measurement.dt.desc()).limit(200))).all():
        d = as_dict(m)
        if not user.is_owner:
            d["penalty"] = d["reversal"] = None
        meas.append(d)
    return {"day": cur, "prev_day": prev, "next_day": nxt, "warehouses": whs,
            "commissions": [comm[s] for s in ours if s in comm], "measurements": meas}


# ---------- финансы (только руководитель) ----------

@app.get("/api/sellers/{seller_id}/finance", dependencies=[Depends(owner)])
async def finance_report(seller_id: int, days: int = 30, session: AsyncSession = Depends(get_session)):
    await seller_or_404(seller_id, session)
    return await finance_runner.get_report(session, seller_id, max(7, min(90, days)))


# новая главная — отдельным модулем: ему нужны проверки входа и сводка магазина, объявленные выше
from . import home_api  # noqa: E402

app.include_router(home_api.router)
from . import compare_api  # noqa: E402
app.include_router(compare_api.router)
from .labels import api as labels_api, catalog as labels_catalog, store as labels_store  # noqa: E402
for _r in (labels_api, labels_catalog, labels_store):
    app.include_router(_r.router)
