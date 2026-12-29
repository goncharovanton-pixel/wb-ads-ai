"""API «Сравнить товары»: подборки в границах аккаунта, расчёт, справочные ставки WB (только чтение базы сервиса).

Сеть не используется: ставки берутся из уже загруженных сервисом тарифов и комиссий (`news_runner`).
Ключи и токены сюда не попадают и в ответ не уходят."""
import json
from datetime import date, datetime, timezone
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from . import compare
from .auth import Principal
from .db import get_session
from .main import audit, auth
from .models import CommissionRate, CompareSet, Seller, TariffWarehouse, now

router = APIRouter()
MAX_ITEMS = 12
TARIFF_MONEY = ("delivery_fwd", "reverse", "acceptance", "storage_per_day", "fbs_handling")  # суммы по тарифу площадки


class SetIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    seller_id: Optional[int] = None
    data: dict[str, Any] = Field(default_factory=dict)


class CalcIn(BaseModel):
    common: dict[str, Any] = Field(default_factory=dict)
    items: list[dict[str, Any]] = Field(default_factory=list, max_length=MAX_ITEMS)
    budget: Optional[float] = None
    horizon_days: Optional[int] = None
    target: Optional[float] = None
    stress: dict[str, Any] = Field(default_factory=dict)
    fx: Optional[dict[str, Any]] = None


def _out(x: CompareSet, full: bool = True) -> dict:
    d = {"id": x.id, "name": x.name, "seller_id": x.seller_id, "updated_at": x.updated_at, "updated_by": x.updated_by}
    if full:
        d["data"] = json.loads(x.data or "{}")
    else:
        d["items"] = len(json.loads(x.data or "{}").get("items") or [])
    return d


async def _own(session, user: Principal, set_id: int) -> CompareSet:
    x = await session.get(CompareSet, set_id)
    if x is None or x.account_id != user.account_id:   # чужой аккаунт — как будто нет
        raise HTTPException(404, "Подборка не найдена")
    return x


async def _check_seller(session, user: Principal, seller_id: Optional[int]) -> None:
    if seller_id is None:
        return
    s = await session.get(Seller, seller_id)
    if s is None or s.account_id != user.account_id:
        raise HTTPException(404, "Кабинет не найден")


def _validate(data: dict) -> dict:
    if len(data.get("items") or []) > MAX_ITEMS:
        raise HTTPException(422, f"Не больше {MAX_ITEMS} кандидатов в подборке")
    if len(json.dumps(data)) > 200_000:
        raise HTTPException(422, "Подборка слишком большая")
    return data


@router.get("/api/compare/sets")
async def sets_list(user: Principal = Depends(auth), session: AsyncSession = Depends(get_session)):
    rows = (await session.scalars(select(CompareSet).where(CompareSet.account_id == user.account_id).order_by(CompareSet.updated_at.desc()))).all()
    return [_out(x, False) for x in rows]


@router.post("/api/compare/sets")
async def sets_create(body: SetIn, user: Principal = Depends(auth), session: AsyncSession = Depends(get_session)):
    await _check_seller(session, user, body.seller_id)
    x = CompareSet(account_id=user.account_id, seller_id=body.seller_id, name=body.name.strip(),
                   data=json.dumps(_validate(body.data), ensure_ascii=False), updated_by=user.login)
    session.add(x)
    await audit(session, user, "compare_create", body.name[:100], body.seller_id)
    await session.commit()
    return _out(x)


@router.get("/api/compare/sets/{set_id}")
async def sets_get(set_id: int, user: Principal = Depends(auth), session: AsyncSession = Depends(get_session)):
    return _out(await _own(session, user, set_id))


@router.put("/api/compare/sets/{set_id}")
async def sets_put(set_id: int, body: SetIn, user: Principal = Depends(auth), session: AsyncSession = Depends(get_session)):
    x = await _own(session, user, set_id)
    await _check_seller(session, user, body.seller_id)
    x.name, x.seller_id, x.updated_by, x.updated_at = body.name.strip(), body.seller_id, user.login, now()
    x.data = json.dumps(_validate(body.data), ensure_ascii=False)
    await audit(session, user, "compare_update", x.name[:100], x.seller_id)
    await session.commit()
    return _out(x)


@router.post("/api/compare/sets/{set_id}/duplicate")
async def sets_dup(set_id: int, user: Principal = Depends(auth), session: AsyncSession = Depends(get_session)):
    x = await _own(session, user, set_id)
    y = CompareSet(account_id=x.account_id, seller_id=x.seller_id, name=(x.name + " (копия)")[:200], data=x.data, updated_by=user.login)
    session.add(y)
    await session.commit()
    return _out(y)


@router.delete("/api/compare/sets/{set_id}")
async def sets_del(set_id: int, user: Principal = Depends(auth), session: AsyncSession = Depends(get_session)):
    x = await _own(session, user, set_id)
    await audit(session, user, "compare_delete", x.name[:100], x.seller_id)
    await session.delete(x)
    await session.commit()
    return {"ok": True}


def prepare(body: CalcIn) -> tuple[dict, list[dict], list[str]]:
    """Валюта тарифа и расчёта различаются: суммы по тарифу пересчитываются только по курсу с датой и источником.
    Без курса такие суммы обнуляются в None — товар получает «нет данных», а не тихую смесь BYN и RUB."""
    common = dict(body.common)
    calc_cur = common.get("currency") or "RUB"
    notes: list[str] = []
    items = []
    for it in body.items:
        it = dict(it)
        cur = it.get("tariff_currency") or common.get("tariff_currency") or calc_cur
        k, err = compare.money_scale(cur, calc_cur, body.fx)
        for f in TARIFF_MONEY:
            v = compare.num(it.get(f) if it.get(f) not in (None, "") else common.get(f))
            if v is not None and k is not None:
                it[f] = v * k
            else:
                it.pop(f, None)
        if err:
            it["fx_error"] = err
            notes.append(f"{it.get('name') or 'Товар'}: {err}")
        items.append(it)
    for f in TARIFF_MONEY:   # в общих настройках остаётся только то, что уже переведено в позиции
        common.pop(f, None)
    return common, items, notes


@router.post("/api/compare/calc")
async def calc(body: CalcIn, user: Principal = Depends(auth)):
    common, items, notes = prepare(body)
    r = compare.compare(common, items, body.budget, body.horizon_days, body.target or 0, body.stress)
    if notes:
        r["notes"] = notes
    return r


def _field(v: Optional[float], day: Optional[str], today: date, source: str, cur: str) -> dict:
    if v is None or day is None:
        return {"value": None, "status": "unknown", "source": source, "note": "нет данных — введите вручную"}
    age = (today - date.fromisoformat(day)).days
    if age > compare.STALE_DAYS:
        return {"value": None, "status": "stale", "suggested": v, "day": day, "source": source, "currency": cur,
                "note": f"данные от {day} устарели ({age} дн.): сами не подставляем, подтвердите вручную"}
    return {"value": v, "status": "ok", "day": day, "source": source, "currency": cur, "manual": False}


@router.get("/api/compare/rates")
async def rates(seller_id: int, country: str = "RU", scheme: str = "fbw", warehouse: Optional[str] = None,
                subject: Optional[str] = None, volume_l: Optional[float] = None,
                user: Principal = Depends(auth), session: AsyncSession = Depends(get_session)):
    """Справочные ставки WB из загруженных сервисом данных. Только чтение, источник и дата — в каждом поле.
    Нет данных, устарели или условия не поддерживаются — value null и причина; нулей и чужих ставок нет."""
    s = await session.get(Seller, seller_id)
    if s is None or s.account_id != user.account_id:
        raise HTTPException(404, "Кабинет не найден")
    if scheme not in compare.SCHEMES:
        raise HTTPException(422, "Схема: fbw или fbs")
    out: dict = {"seller_id": seller_id, "scheme": scheme, "country": country, "fields": {}}
    if s.platform != "wb":
        out["unsupported"] = "Автоматические ставки есть только для WB; введите вручную."
        return out
    if country != "RU":
        out["unsupported"] = "Загруженные тарифы WB относятся к России; для других стран введите ставки вручную."
        return out
    today = datetime.now(timezone.utc).date()
    if subject:
        c = await session.scalar(select(CommissionRate).where(CommissionRate.seller_id == seller_id, CommissionRate.subject == subject))
        out["fields"]["commission"] = _field(getattr(c, scheme, None) if c else None, c.updated_day if c else None, today,
                                             "WB: комиссии по предметам", "%")
    if warehouse:
        t = await session.scalar(select(TariffWarehouse).where(
            TariffWarehouse.seller_id == seller_id, TariffWarehouse.warehouse == warehouse,
            TariffWarehouse.day <= today.isoformat()).order_by(TariffWarehouse.day.desc()))
        src = "WB: тарифы коробов"
        if t is None:
            out["fields"]["delivery_fwd"] = _field(None, None, today, src, "RUB")
        else:
            base, lit = (t.delivery_base, t.delivery_liter) if scheme == "fbw" else (t.fbs_base, t.fbs_liter)
            out["fields"]["delivery_fwd"] = _field(compare.delivery_by_volume(base, lit, volume_l), t.day, today, src, "RUB")
            if scheme == "fbw":
                out["fields"]["storage_per_day"] = _field(compare.delivery_by_volume(t.storage_base, t.storage_liter, volume_l),
                                                          t.day, today, src, "RUB")
    return out
