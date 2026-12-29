"""Этикетки из локального каталога кабинета: только чтение того, что уже загружено в базу.

Запросов к WB и Ozon здесь нет. Контракт источника — таблица Product:
  WB   — nm_id, артикул продавца, название, штрихкоды карточки [{sku, size}] (news_runner);
  Ozon — sku площадки (в nm_id), offer_id (артикул) и название. Штрихкодов каталог Ozon не хранит:
         строка создаётся с пустым кодом, его вводит пользователь.
Цвета и бренда в каталоге нет. Значения не придумываются: чего нет — то пусто.
Доступ к кабинету проверяет общий _tenant_guard по seller_id в пути."""
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..auth import Principal
from ..db import get_session
from ..main import auth
from ..models import Product, Seller
from ..supply_requests import parse_barcodes
from . import barcodes
from .schema import MAX_ROWS, Strict

router = APIRouter(prefix="/api/labels/catalog")
PAGE = 50
PLATFORM = {"wb": "WB", "ozon": "Ozon"}


class LookupIn(Strict):
    lines: list[str] = Field(min_length=1, max_length=MAX_ROWS)  # «артикул» или «артикул;копий»


async def _seller(session, seller_id: int) -> Seller:
    s = await session.get(Seller, seller_id)
    if s is None:
        raise HTTPException(404, "Не найдено")
    return s


async def _variants(session, seller: Seller) -> list:
    """Один вариант — один штрихкод карточки (или сам товар, если штрихкодов нет)."""
    out = []
    source = f"{PLATFORM.get(seller.platform, seller.platform)} · {seller.name}"[:250]
    products = await session.scalars(select(Product).where(Product.seller_id == seller.id)
                                     .order_by(Product.vendor_code, Product.nm_id))
    for p in products:
        skus = parse_barcodes(p.barcodes) if seller.platform == "wb" else []
        for n, b in enumerate(skus or [{}]):
            code = str(b.get("sku") or "")
            size = str(b.get("size") or "")
            item = {"kind": "product", "code": code[:64], "name": (p.title or "")[:250],
                    "symbology": "code128" if code and barcodes.validate("ean13", code) else "ean13",
                    "vendor_code": (p.vendor_code or "")[:100], "mp_code": str(p.nm_id),
                    "size": "" if size == "0" else size[:60], "copies": 1, "pictograms": [], "source": source}
            out.append({"key": f"{p.nm_id}:{n}", "nm_id": p.nm_id, "item": item})
    return out


@router.get("")
async def shops(user: Principal = Depends(auth), session: AsyncSession = Depends(get_session)):
    found = await session.scalars(select(Seller).where(Seller.account_id == user.account_id).order_by(Seller.id))
    return [{"id": s.id, "name": s.name, "platform": s.platform} for s in found]


@router.get("/{seller_id}")
async def search(seller_id: int, q: str = "", nm_id: Optional[int] = None, offset: int = 0,
                 user: Principal = Depends(auth), session: AsyncSession = Depends(get_session)):
    found = await _variants(session, await _seller(session, seller_id))
    needle = q.strip().casefold()
    if nm_id is not None:
        found = [v for v in found if v["nm_id"] == nm_id]
    if needle:
        found = [v for v in found if any(needle in v["item"][k].casefold() for k in ("vendor_code", "name", "code", "mp_code"))]
    offset = max(0, offset)
    return {"total": len(found), "page": PAGE, "items": found[offset:offset + PAGE]}


@router.post("/{seller_id}/lookup")
async def lookup(seller_id: int, body: LookupIn, user: Principal = Depends(auth), session: AsyncSession = Depends(get_session)):
    """Список артикулов, штрихкодов или номеров товара. Только точное совпадение; сомнительное не подставляется."""
    variants = await _variants(session, await _seller(session, seller_id))
    items, missing = [], []
    for line in body.lines:
        line = line.strip()[:200]
        if not line:
            continue
        key, _, count = line.replace("\t", ";").partition(";")
        key, count = key.strip(), count.strip() or "1"
        if not count.isdigit() or not 1 <= int(count) <= 500:
            missing.append({"line": line, "reason": "количество — целое от 1 до 500"})
            continue
        hits = []
        for field in ("code", "vendor_code", "mp_code"):  # сначала штрихкод: он указывает ровно на один вариант
            hits = [v for v in variants if v["item"][field] and v["item"][field].casefold() == key.casefold()]
            if hits:
                break
        if len(hits) == 1:
            items.append({**hits[0]["item"], "copies": int(count)})
        else:
            missing.append({"line": line, "reason": f"вариантов: {len(hits)} — выберите в списке или укажите штрихкод"
                            if hits else "не найден в этом магазине"})
    return {"items": items, "missing": missing}
