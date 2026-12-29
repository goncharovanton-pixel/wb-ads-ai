"""«Мои макеты»: сохранение, копия, перенос строк, удаление.

Макет личный: все запросы отбирают по аккаунту и пользователю, чужой номер — 404. Любое изменение требует
номер версии, которую видела вкладка: устаревшая получает 409 и ничего не затирает."""
import json
import secrets
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import Field
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..auth import Principal
from ..db import get_session
from ..main import auth
from ..models import LabelLayout, now
from .schema import MAX_ROWS, Item, Settings, Strict

router = APIRouter(prefix="/api/labels/layouts")
MAX_LAYOUTS = 200
STALE = "Макет уже изменён в другой вкладке. Откройте его заново или сохраните как новый"


class LayoutIn(Strict):
    name: str = Field(min_length=1, max_length=120, pattern=r"\S")
    settings: Settings = Field(default_factory=Settings)
    items: list[Item] = Field(min_length=1, max_length=MAX_ROWS)


class LayoutSave(LayoutIn):
    version: int


class CopyIn(Strict):
    name: str = Field(min_length=1, max_length=120, pattern=r"\S")


class RowIn(Strict):
    """Перенос или копия строки `row` в другой свой макет."""
    row: int = Field(ge=0, lt=MAX_ROWS)
    target: str = Field(max_length=32)
    version: int
    target_version: int
    move: bool = False


def _uid(user: Principal) -> int:
    return user.user_id or 0


def _mine(user: Principal):
    return (LabelLayout.account_id == user.account_id, LabelLayout.user_id == _uid(user))


def _kind(items: list) -> str:
    kinds = {i["kind"] for i in items}
    return kinds.pop() if len(kinds) == 1 else "mixed"


def _data(settings: dict, items: list) -> str:
    if settings.get("design") is None:  # макет без своего дизайна читается и предыдущей версией
        settings = {k: v for k, v in settings.items() if k != "design"}
    return json.dumps({"settings": settings, "items": items}, ensure_ascii=False)


def _head(x: LabelLayout) -> dict:
    return {"id": x.id, "name": x.name, "kind": x.kind, "version": x.version,
            "rows": len(json.loads(x.data)["items"]), "updated_at": x.updated_at.isoformat()}


def _full(x: LabelLayout) -> dict:
    return {**_head(x), **json.loads(x.data)}


async def _get(session, user: Principal, lid: str) -> LabelLayout:
    x = await session.scalar(select(LabelLayout).where(LabelLayout.id == lid, *_mine(user))
                             .execution_options(populate_existing=True))
    if x is None:
        raise HTTPException(404, "Макет не найден")
    return x


async def _add(session, user: Principal, name: str, data: str) -> LabelLayout:
    count = await session.scalar(select(func.count()).select_from(LabelLayout).where(*_mine(user)))
    if count >= MAX_LAYOUTS:
        raise HTTPException(422, f"Не больше {MAX_LAYOUTS} макетов — удалите ненужные")
    x = LabelLayout(id=secrets.token_hex(16), account_id=user.account_id, user_id=_uid(user), name=name.strip(),
                    kind=_kind(json.loads(data)["items"]), data=data, version=1, created_at=now(), updated_at=now())
    session.add(x)
    await session.commit()
    return x


async def _write(session, user: Principal, lid: str, version: int, **values) -> None:
    """Изменить, только если версия всё ещё та: проверка и запись — один запрос."""
    r = await session.execute(update(LabelLayout).where(LabelLayout.id == lid, LabelLayout.version == version, *_mine(user))
                              .values(version=version + 1, updated_at=now(), **values))
    if r.rowcount != 1:
        await session.rollback()
        await _get(session, user, lid)  # чужой или удалённый — 404
        raise HTTPException(409, STALE)


@router.get("")
async def layouts(q: str = "", kind: str = "", user: Principal = Depends(auth), session: AsyncSession = Depends(get_session)):
    found = (await session.scalars(select(LabelLayout).where(*_mine(user)).order_by(LabelLayout.updated_at.desc()))).all()
    needle = q.strip().casefold()  # в Python: SQLite не умеет сравнивать кириллицу без учёта регистра
    return [_head(x) for x in found if needle in x.name.casefold() and (not kind or x.kind == kind)]


@router.post("")
async def create(body: LayoutIn, user: Principal = Depends(auth), session: AsyncSession = Depends(get_session)):
    d = body.model_dump()
    return _full(await _add(session, user, body.name, _data(d["settings"], d["items"])))


@router.get("/{lid}")
async def read(lid: str, user: Principal = Depends(auth), session: AsyncSession = Depends(get_session)):
    return _full(await _get(session, user, lid))


@router.put("/{lid}")
async def save(lid: str, body: LayoutSave, user: Principal = Depends(auth), session: AsyncSession = Depends(get_session)):
    d = body.model_dump()
    await _write(session, user, lid, body.version, name=body.name.strip(), kind=_kind(d["items"]),
                 data=_data(d["settings"], d["items"]))
    await session.commit()
    return _full(await _get(session, user, lid))


@router.post("/{lid}/copy")
async def copy(lid: str, body: CopyIn, user: Principal = Depends(auth), session: AsyncSession = Depends(get_session)):
    x = await _get(session, user, lid)
    return _full(await _add(session, user, body.name, x.data))


@router.post("/{lid}/row")
async def transfer(lid: str, body: RowIn, user: Principal = Depends(auth), session: AsyncSession = Depends(get_session)):
    if body.target == lid:
        raise HTTPException(422, "Выберите другой макет")
    source, target = await _get(session, user, lid), await _get(session, user, body.target)
    if source.version != body.version or target.version != body.target_version:
        raise HTTPException(409, STALE)
    src, dst = json.loads(source.data), json.loads(target.data)
    if body.row >= len(src["items"]):
        raise HTTPException(422, "Такой строки нет")
    if len(dst["items"]) >= MAX_ROWS:
        raise HTTPException(422, f"В макете уже {MAX_ROWS} строк")
    item = src["items"][body.row]
    if body.move:
        if len(src["items"]) == 1:
            raise HTTPException(422, "Это единственная строка: скопируйте её или удалите макет")
        del src["items"][body.row]
    dst["items"].append(item)
    await _write(session, user, target.id, body.target_version, kind=_kind(dst["items"]),
                 data=_data(dst["settings"], dst["items"]))
    if body.move:
        await _write(session, user, lid, body.version, kind=_kind(src["items"]), data=_data(src["settings"], src["items"]))
    await session.commit()  # обе записи или ни одной
    return _full(await _get(session, user, lid))


@router.delete("/{lid}")
async def remove(lid: str, version: int, user: Principal = Depends(auth), session: AsyncSession = Depends(get_session)):
    r = await session.execute(delete(LabelLayout).where(LabelLayout.id == lid, LabelLayout.version == version, *_mine(user)))
    if r.rowcount != 1:
        await session.rollback()
        await _get(session, user, lid)
        raise HTTPException(409, STALE)
    await session.commit()
    return {"ok": True}
