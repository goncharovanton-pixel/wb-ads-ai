"""Клиент Ozon: Seller API (товары, остатки, продажи, финансы; ключ Client-Id + Api-Key) и Performance API
(реклама; сервисный аккаунт client_id + client_secret, OAuth). Только официальные API Ozon.

Ozon часто меняет методы (например, финансовые транзакции), поэтому разбор ответов отдельно (ozon_orders) и строгий:
непонятный ответ — ошибка, а не пустой список. Форму ответов живого кабинета показывает ozon_runner.probe.
"""
import asyncio
import hashlib
import logging
import time
from typing import Optional

import httpx

from . import ozon_orders

log = logging.getLogger("wbads.ozon")
SELLER = "https://api-seller.ozon.ru"
PERF = "https://api-performance.ozon.ru"
MAX_PAGES = 3000  # 300 тыс. отправлений за окно: больше — почти наверняка сбой курсора


class OzonError(Exception):
    pass


class OzonNetworkError(OzonError):
    """Ответ не получен: запрос мог и пройти (для записи исход неизвестен)."""


class SellerAPI:
    # общий лимит Seller API ~50 запросов в секунду на Client-Id; держим с запасом
    _last: dict[str, float] = {}

    def __init__(self, client_id: str, api_key: str):
        self.client_id, self.api_key = str(client_id).strip(), api_key.strip()

    async def call(self, path: str, body: Optional[dict] = None, method: str = "POST"):
        gap = 0.25 - (time.monotonic() - self._last.get(self.client_id, 0))
        if gap > 0:
            await asyncio.sleep(gap)
        SellerAPI._last[self.client_id] = time.monotonic()
        headers = {"Client-Id": self.client_id, "Api-Key": self.api_key, "Content-Type": "application/json"}
        for attempt in range(4):
            try:
                async with httpx.AsyncClient(timeout=60) as c:
                    r = await c.request(method, SELLER + path, headers=headers, json=body if method != "GET" else None)
            except httpx.HTTPError as e:
                raise OzonNetworkError(f"{path}: Ozon не ответил ({type(e).__name__})") from e
            if r.status_code == 429 and attempt < 3:
                await asyncio.sleep(2 ** attempt * 2)
                continue
            if r.status_code >= 400:
                try:
                    msg = r.json().get("message") or r.text[:300]
                except Exception:
                    msg = r.text[:300]
                raise OzonError(f"{path}: Ozon {r.status_code}: {msg}")
            return r.json() if r.content else {}
        raise OzonError(f"{path}: Ozon ограничил запросы")

    async def postings(self, path: str, since: str, to: str) -> list[dict]:
        """Все отправления за период (UTC). Страницы по 100 (предел метода) и курсор; недочитанный список — ошибка."""
        return await self._pages(path, "postings", lambda cur: {"filter": {"since": since, "to": to}, "limit": 100, "cursor": cur, "sort_dir": "ASC"},
                                 lambda d, rows: d["has_next"])

    async def stocks(self) -> list[dict]:
        """Остатки всех товаров. Пустой курсор или пустая страница — конец списка."""
        return await self._pages("/v4/product/info/stocks", "items", lambda cur: {"filter": {"visibility": "ALL"}, "limit": 1000, "cursor": cur},
                                 lambda d, rows: bool(rows and d.get("cursor")))

    async def _pages(self, path: str, key: str, request, more) -> list[dict]:
        out, cur, seen = [], "", {""}
        for _ in range(MAX_PAGES):
            d = ozon_orders.body(await self.call(path, request(cur)))
            rows = d.get(key)
            if not isinstance(rows, list) or (key == "postings" and not isinstance(d.get("has_next"), bool)):
                raise ozon_orders.OzonFormatError(f"{path}: в ответе нет списка {key} или признака продолжения")
            out += rows
            if not more(d, rows):
                return out
            cur = str(d.get("cursor") or "")
            if cur in seen:  # курсор стоит на месте: список неполный, цикл бесконечный
                raise ozon_orders.OzonFormatError(f"{path}: Ozon не отдал следующую страницу, список неполный")
            seen.add(cur)
        raise ozon_orders.OzonFormatError(f"{path}: слишком много страниц, список неполный")

    async def info(self) -> Optional[dict]:
        """Название компании продавца (если метод доступен ключу); None — не удалось."""
        try:
            d = await self.call("/v1/seller/info", {})
        except OzonError:
            return None
        comp = d.get("company") or d.get("result") or d
        name = comp.get("name") or comp.get("legal_name") or comp.get("company_name") if isinstance(comp, dict) else None
        return {"name": name} if name else None

    async def check(self) -> dict:
        """Проверка ключа: список товаров (1 шт.)."""
        data = await self.call("/v3/product/list", {"filter": {"visibility": "ALL"}, "limit": 1, "last_id": ""})
        return {"products": (data.get("result") or {}).get("total")}


class PerfAPI:
    """Performance API: токен живёт ~30 минут, берём заново по client_credentials."""
    _tokens: dict[tuple[str, str], tuple[str, float]] = {}

    def __init__(self, client_id: str, client_secret: str):
        self.client_id, self.client_secret = client_id.strip(), client_secret.strip()

    @property
    def _key(self) -> tuple[str, str]:
        """Выданный токен принадлежит паре: другой секрет к тому же Client ID проверяется заново."""
        return self.client_id, hashlib.sha256(self.client_secret.encode()).hexdigest()

    async def _token(self) -> str:
        tok = self._tokens.get(self._key)
        if tok and tok[1] > time.time() + 60:
            return tok[0]
        try:
            async with httpx.AsyncClient(timeout=30) as c:
                r = await c.post(PERF + "/api/client/token", json={
                    "client_id": self.client_id, "client_secret": self.client_secret, "grant_type": "client_credentials"})
        except httpx.HTTPError as e:
            raise OzonNetworkError(f"Performance: Ozon не ответил ({type(e).__name__})") from e
        if r.status_code == 429 or r.status_code >= 500:  # это не отказ в ключе: ключ не проверен
            raise OzonNetworkError(f"Performance: Ozon временно недоступен ({r.status_code})")
        if r.status_code >= 400:
            raise OzonError(f"Performance: ключ не принят ({r.status_code})")
        try:
            d = r.json()
            token, ttl = str(d["access_token"]), int(d.get("expires_in") or 1800)
        except (ValueError, KeyError, TypeError) as e:
            raise OzonNetworkError("Performance: непонятный ответ Ozon") from e
        PerfAPI._tokens[self._key] = (token, time.time() + ttl)
        return token

    async def call(self, path: str, body: Optional[dict] = None, method: str = "GET", params: Optional[dict] = None):
        headers = {"Authorization": "Bearer " + await self._token()}
        for attempt in range(4):
            try:
                async with httpx.AsyncClient(timeout=60) as c:
                    r = await c.request(method, PERF + path, headers=headers, params=params,
                                        json=body if method != "GET" else None)
            except httpx.HTTPError as e:
                raise OzonNetworkError(f"{path}: Ozon не ответил ({type(e).__name__})") from e
            if r.status_code == 429 and attempt < 3:
                await asyncio.sleep(2 ** attempt * 3)
                continue
            if r.status_code >= 400:
                raise OzonError(f"{path}: Ozon {r.status_code}: {r.text[:300]}")
            ctype = r.headers.get("content-type", "")
            return r.json() if "json" in ctype else r.content
        raise OzonError(f"{path}: Ozon ограничил запросы")

    async def check(self) -> dict:
        data = await self.call("/api/client/campaign")
        rows = data.get("list") if isinstance(data, dict) else None
        return {"campaigns": len(rows or [])}
