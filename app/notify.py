"""Уведомления в Telegram.

Бот один на сервис: токен вводит владелец платформы (хранится зашифрованным в app_settings). У каждого
аккаунта свой код привязки: ссылка t.me/<бот>?start=<код>, бот видит /start <код> и запоминает чат за этим
аккаунтом — участник фокус-группы получает только свои уведомления. Ошибки Telegram только пишутся в лог.
"""
import logging
import secrets
import time
from typing import Optional

import httpx
from sqlalchemy import select

from .crypto import decrypt, encrypt
from .db import Session
from .models import AppSetting, TgChat

log = logging.getLogger("wbads.notify")
API = "https://api.telegram.org"
_recent: dict[str, float] = {}  # текст -> когда отправлен: одно и то же не чаще раза в DEDUP с
DEDUP = 3600
_offset = {"v": 0}


async def _get(session, key: str) -> Optional[str]:
    row = await session.get(AppSetting, key)
    return row.value if row else None


async def _set(session, key: str, value: Optional[str]):
    row = await session.get(AppSetting, key)
    if row is None:
        session.add(AppSetting(key=key, value=value))
    else:
        row.value = value


async def bot_token(session) -> Optional[str]:
    enc = await _get(session, "tg_token")
    if not enc:
        return None
    try:
        return decrypt(enc)
    except Exception:
        return None


async def _api(token: str, method: str, **kw) -> dict:
    async with httpx.AsyncClient(timeout=40) as http:
        r = await http.post(f"{API}/bot{token}/{method}", **kw)
    data = r.json() if r.content else {}
    if not data.get("ok"):
        raise RuntimeError(f"Telegram {method}: {data.get('description') or r.status_code}")
    return data.get("result")


async def code_for(session, account_id: int) -> str:
    """Код привязки чата к аккаунту (создаётся при первом запросе)."""
    key = f"tg_code:{account_id}"
    code = await _get(session, key)
    if not code:
        code = secrets.token_urlsafe(9)
        await _set(session, key, code)
        await session.commit()
    return code


async def connect(session, token: str, account_id: int = 1) -> dict:
    """Проверить токен бота и сохранить. Возвращает имя бота и ссылку для привязки чата."""
    me = await _api(token.strip(), "getMe")
    await _set(session, "tg_token", encrypt(token.strip()))
    await _set(session, "tg_bot", me.get("username"))
    await session.commit()
    return await status(session, account_id)


async def disconnect(session):
    await _set(session, "tg_token", None)
    await _set(session, "tg_bot", None)
    for c in (await session.scalars(select(TgChat))).all():  # бот один на сервис — отвязываются все
        await session.delete(c)
    await session.commit()


async def status(session, account_id: int = 1) -> dict:
    bot = await _get(session, "tg_bot")
    connected = bool(await _get(session, "tg_token"))
    code = await code_for(session, account_id) if connected else None
    chats = (await session.scalars(select(TgChat).where(TgChat.account_id == account_id))).all()
    return {"connected": connected, "bot": bot,
            "link": f"https://t.me/{bot}?start={code}" if bot and code else None,
            "chats": [{"chat_id": c.chat_id, "title": c.title} for c in chats]}


async def poll():
    """Забирает сообщения боту: /start <код> — привязать чат, /status — короткая сводка. Раз в минуту."""
    async with Session() as session:
        token = await bot_token(session)
        if not token:
            return
        codes = {r.value: int(r.key.split(":", 1)[1]) for r in (await session.scalars(
            select(AppSetting).where(AppSetting.key.like("tg_code:%")))).all() if r.value}
        try:
            updates = await _api(token, "getUpdates", json={"offset": _offset["v"], "timeout": 0})
        except Exception as e:
            log.warning("telegram poll: %s", e)
            return
        for u in updates or []:
            _offset["v"] = max(_offset["v"], u["update_id"] + 1)
            m = u.get("message") or {}
            chat, text = m.get("chat") or {}, (m.get("text") or "").strip()
            if not chat:
                continue
            if text.startswith("/start"):
                acc = codes.get(text.split(maxsplit=1)[-1])
                if acc:
                    row = await session.get(TgChat, chat["id"])
                    title = chat.get("title") or " ".join(filter(None, [chat.get("first_name"), chat.get("last_name")]))
                    if row is None:
                        session.add(TgChat(chat_id=chat["id"], account_id=acc, title=title or str(chat["id"]),
                                           user=chat.get("username") or ""))
                    else:
                        row.account_id = acc
                    await session.commit()
                    await _send_one(token, chat["id"], "✅ Чат подключён: сюда будут приходить уведомления WB Ads AI.")
                else:
                    await _send_one(token, chat["id"], "Чтобы подключить уведомления, откройте ссылку из «Настроек» панели.")
            elif text.startswith("/status") and (row := await session.get(TgChat, chat["id"])):
                from . import reports
                await _send_one(token, chat["id"], await reports.status_text(session, row.account_id))


async def _send_one(token: str, chat_id: int, text: str):
    try:
        await _api(token, "sendMessage", json={"chat_id": chat_id, "text": text[:4000], "disable_web_page_preview": True})
    except Exception as e:
        log.warning("telegram send %s: %s", chat_id, e)


async def send(text: str, seller=None, dedup: bool = True, key: Optional[str] = None, window: int = DEDUP,
               account_id: Optional[int] = None):
    """Сообщение в чаты аккаунта (кабинета seller, иначе account_id, иначе владельца платформы).
    key/window — не повторять одно и то же событие чаще раза в window секунд (по умолчанию — по тексту, раз в час)."""
    acc = (seller.account_id or 1) if seller is not None else (account_id or 1)
    if seller is not None:
        text = f"[{seller.name}] {text}"
    t = time.time()
    if dedup:
        k = key or text
        if _recent.get(f"{acc}:{k}", 0) > t - window:
            return
        _recent[f"{acc}:{k}"] = t
    try:
        async with Session() as session:
            token = await bot_token(session)
            chats = (await session.scalars(select(TgChat).where(TgChat.account_id == acc))).all() if token else []
    except Exception as e:
        log.warning("telegram: %s", e)
        return
    for c in chats:
        await _send_one(token, c.chat_id, text)


async def send_file(path: str, caption: str, account_id: int = 1):
    """Файл в чаты аккаунта (копия базы — только владельцу платформы). Telegram принимает до 50 МБ."""
    async with Session() as session:
        token = await bot_token(session)
        chats = (await session.scalars(select(TgChat).where(TgChat.account_id == account_id))).all() if token else []
    for c in chats:
        try:
            with open(path, "rb") as f:
                await _api(token, "sendDocument", data={"chat_id": c.chat_id, "caption": caption[:1000]},
                           files={"document": (path.rsplit("/", 1)[-1], f)})
        except Exception as e:
            log.warning("telegram file %s: %s", c.chat_id, e)
