"""Отзывы, вопросы и чаты: синхронизация с WB, черновики ИИ, отправка.

Отправка в WB — только если сервис не в DRY_RUN. В режиме auto отправляется то, что проходит comms.auto_ok;
остальное ждёт утверждения в панели. Лимиты WB строгие: за цикл — немного запросов и немного ответов.
"""
import asyncio
import logging
from datetime import datetime, timezone

from sqlalchemy import select

from . import advisor, comms
from .config import settings
from .crypto import decrypt
from .models import Chat, ChatMessage, Review, Seller, Stock
from .wb_client import CommClient, RateLimited

log = logging.getLogger("comms")
LOCK = __import__("asyncio").Lock()  # свой замок: ответы ИИ долгие и не должны держать цикл ставок
DRAFTS_PER_CYCLE = 25
SENDS_PER_CYCLE = 25
EVENT_PAGES = 5
CHAT_FRESH_DAYS = 3


def now():
    return datetime.now(timezone.utc)


async def sync_reviews(session, seller: Seller, client: CommClient) -> int:
    """Новые неотвеченные отзывы и вопросы (последние 100 каждого вида). Отвеченные в WB помечаем отправленными."""
    got = 0
    for kind, fetch, key in (("review", client.feedbacks, "feedbacks"), ("question", client.questions, "questions")):
        data = await fetch(answered=False, take=100)
        seen = set()
        await session.commit()
        for f in data.get(key) or []:
            r = comms.parse_feedback(f, kind)
            if not r:
                continue
            seen.add(r["wb_id"])
            row = await session.scalar(select(Review).where(Review.seller_id == seller.id, Review.wb_id == r["wb_id"]))
            if row is None:
                row = Review(seller_id=seller.id, **{k: v for k, v in r.items() if k != "answered"})
                if not comms.recent(r["created"], seller.reviews_days or 30):
                    row.status, row.note = "skipped", f"старше {seller.reviews_days or 30} дней"
                session.add(row)
                got += 1
    await session.commit()
    return got


async def sync_chats(session, seller: Seller, client: CommClient) -> int:
    """События чатов с курсора; список чатов — ради подписи replySign и товара."""
    got = 0
    for _ in range(EVENT_PAGES):
        res = await client.events(seller.chat_next)
        events = res.get("events") or []
        for e in events:
            m = comms.parse_event(e)
            if not m:
                continue
            if await session.scalar(select(ChatMessage.id).where(ChatMessage.seller_id == seller.id, ChatMessage.event_id == m["event_id"])):
                continue
            session.add(ChatMessage(seller_id=seller.id, chat_id=m["chat_id"], event_id=m["event_id"], sender=m["sender"],
                                    text=m["text"], has_files=m["has_files"], ts=m["ts"]))
            ch = await _chat(session, seller.id, m["chat_id"])
            ch.client = ch.client or m["client"]
            if m["ts"] >= (ch.last_ts or 0):
                ch.last_ts, ch.last_sender = m["ts"], m["sender"]
                if m["sender"] == "client" and ch.status in ("done", "sent", "skipped", "new", "error"):
                    ch.status, ch.draft, ch.needs_human, ch.note = "new", None, False, None
                elif m["sender"] == "seller":
                    ch.status = "done"
            got += 1
        if res.get("next"):
            seller.chat_next = int(res["next"])
        await session.commit()
        if not events or len(events) < 10:
            break
    for c in await client.chats():
        ch = await _chat(session, seller.id, str(c.get("chatID")))
        ch.reply_sign = c.get("replySign") or ch.reply_sign
        ch.client = c.get("clientName") or ch.client
        ch.nm_id = ((c.get("goodCard") or {}).get("nmID")) or ch.nm_id
    await session.commit()
    return got


async def _chat(session, seller_id: int, chat_id: str) -> Chat:
    ch = await session.scalar(select(Chat).where(Chat.seller_id == seller_id, Chat.chat_id == chat_id))
    if ch is None:
        ch = Chat(seller_id=seller_id, chat_id=chat_id, status="done")
        session.add(ch)
        await session.flush()
    return ch


async def draft_review(session, seller: Seller, row: Review) -> None:
    item = {k: getattr(row, k) for k in ("kind", "rating", "author", "text", "pros", "cons", "product", "article", "has_media")}
    try:
        ai = await advisor.review_reply(item, seller.name, seller.reply_style)
    except Exception as e:
        row.status, row.note = "error", f"ИИ: {e}"[:500]
        return
    text, bad = comms.check_reply(str(ai.get("reply") or ""), comms.REVIEW_MAX)
    row.draft, row.needs_human = text, bool(ai.get("needs_human")) or bool(bad)
    row.note = bad or (str(ai.get("why") or "")[:300] if ai.get("needs_human") else None)
    row.status = "draft"


async def draft_chat(session, seller: Seller, ch: Chat) -> None:
    msgs = (await session.scalars(select(ChatMessage).where(ChatMessage.seller_id == seller.id, ChatMessage.chat_id == ch.chat_id)
                                  .order_by(ChatMessage.ts.desc()).limit(12))).all()[::-1]
    history = [{"кто": "покупатель" if m.sender == "client" else "магазин", "текст": m.text or "",
                **({"вложение": True} if m.has_files else {})} for m in msgs]
    st = await session.scalar(select(Stock).where(Stock.seller_id == seller.id, Stock.nm_id == ch.nm_id)) if ch.nm_id else None
    product = {"артикул WB": ch.nm_id, "название": st.title if st else None, "артикул": st.article if st else None,
               "в наличии, шт.": st.quantity if st else None} if ch.nm_id else None
    try:
        ai = await advisor.chat_reply(history, product, seller.name, seller.reply_style)
    except Exception as e:
        ch.status, ch.note = "error", f"ИИ: {e}"[:500]
        return
    text, bad = comms.check_reply(str(ai.get("reply") or ""), comms.CHAT_MAX)
    ch.draft, ch.draft_for_ts = text, ch.last_ts
    ch.needs_human = bool(ai.get("needs_human")) or bool(bad)
    ch.note = bad or (str(ai.get("why") or "")[:300] if ai.get("needs_human") else None)
    ch.status = "draft"


async def send_review(session, client: CommClient, row: Review, who: str) -> None:
    text, bad = comms.check_reply(row.draft or "", comms.REVIEW_MAX)
    if bad:
        raise ValueError(bad)
    if settings.dry_run:
        raise PermissionError("Включён DRY_RUN: ответы в WB не отправляются")
    if row.kind == "question":
        await client.answer_question(row.wb_id, text)
    else:
        await client.answer_feedback(row.wb_id, text)
    row.status, row.sent_at, row.sent_by, row.note = "sent", now(), who, None


async def send_chat(session, client: CommClient, ch: Chat, who: str) -> None:
    text, bad = comms.check_reply(ch.draft or "", comms.CHAT_MAX)
    if bad:
        raise ValueError(bad)
    if not ch.reply_sign:
        raise ValueError("Нет подписи чата (replySign) — обновите чаты")
    if settings.dry_run:
        raise PermissionError("Включён DRY_RUN: сообщения в WB не отправляются")
    await client.send_chat(ch.reply_sign, text)
    ch.status, ch.note = "sent", f"отправил: {who}"


SEND_GAP = {"sec": 60.0}  # пауза между ответами в очереди (раз в минуту); после 429 удваивается (до 10 мин) — WB наказывает частые ответы


async def send_queue(session, seller: Seller, client: CommClient, limit: int = SENDS_PER_CYCLE) -> int:
    """Очередь, поставленная кнопкой «Ответить на все 4–5★»: черновик (если нет) и отправка по одному.
    Что ИИ пометил «нужен человек» — возвращается в черновики. Лимит WB — останавливаемся, продолжим в цикле."""
    if settings.dry_run:
        return 0
    sent = 0
    for row in (await session.scalars(select(Review).where(Review.seller_id == seller.id, Review.status == "queued")
                                      .order_by(Review.created.desc()).limit(limit))).all():
        if not row.draft:
            await draft_review(session, seller, row)
            if row.status != "draft" or row.needs_human:
                await session.commit()
                continue
        if row.needs_human:
            row.status = "draft"
            continue
        if sent:
            await asyncio.sleep(SEND_GAP["sec"])
        try:
            await send_review(session, client, row, "кнопка 4–5★")
            sent += 1
        except RateLimited:
            SEND_GAP["sec"] = min(SEND_GAP["sec"] * 2, 600)
            row.status = "queued"
            await session.commit()
            raise
        except (ValueError, RuntimeError, PermissionError) as e:
            row.status, row.note = "error", str(e)[:500]
        await session.commit()
    return sent


async def run(session, seller: Seller) -> dict:
    """Цикл: синхронизация, черновики, автоотправка (если разрешено). Лимит WB — выходим тихо, продолжим потом."""
    out = {"reviews": 0, "chats": 0, "drafts": 0, "sent": 0, "limited": None}
    from . import wb_client
    if seller.reviews_mode == "off" and seller.chat_mode == "off":
        return out
    client = CommClient(decrypt(seller.token_enc))
    try:
        busy = (await session.scalars(select(Review.id).where(Review.seller_id == seller.id, Review.status == "queued").limit(1))).first()
        if seller.reviews_mode != "off" and not busy:  # лимит WB — 1 запрос в ~12 мин: пока идёт очередь, бережём его на ответы
            out["reviews"] = await sync_reviews(session, seller, client)
        if seller.chat_mode != "off":
            out["chats"] = await sync_chats(session, seller, client)
    except RateLimited as e:
        out["limited"] = str(e)
    drafts = 0
    if seller.reviews_mode != "off":
        for row in (await session.scalars(select(Review).where(Review.seller_id == seller.id, Review.status == "new")
                                          .order_by(Review.created.desc()).limit(DRAFTS_PER_CYCLE))).all():
            await draft_review(session, seller, row)
            drafts += 1
            await session.commit()
    if seller.chat_mode != "off":
        fresh = int((now().timestamp() - CHAT_FRESH_DAYS * 86400) * 1000)  # старые переписки не поднимаем
        for ch in (await session.scalars(select(Chat).where(Chat.seller_id == seller.id, Chat.status == "new",
                                                            Chat.last_sender == "client", Chat.last_ts >= fresh)
                                         .order_by(Chat.last_ts.desc()).limit(DRAFTS_PER_CYCLE))).all():
            await draft_chat(session, seller, ch)
            drafts += 1
            await session.commit()
    out["drafts"] = drafts
    if settings.dry_run:
        return out
    sent = 0
    try:
        sent += await send_queue(session, seller, client)
        if seller.reviews_mode == "auto":
            for row in (await session.scalars(select(Review).where(Review.seller_id == seller.id, Review.status == "draft",
                                                                   Review.needs_human.is_(False)).limit(SENDS_PER_CYCLE))).all():
                ok, why = comms.auto_ok(row.kind, row.rating, seller.reviews_auto_min or 4, row.needs_human, bool(row.text))
                if not ok:
                    row.note = why
                    continue
                try:
                    await send_review(session, client, row, "auto")
                    sent += 1
                except (ValueError, RuntimeError) as e:
                    if isinstance(e, RateLimited):
                        raise
                    row.status, row.note = "error", str(e)[:500]
                await session.commit()
        if seller.chat_mode == "auto":
            for ch in (await session.scalars(select(Chat).where(Chat.seller_id == seller.id, Chat.status == "draft",
                                                                Chat.needs_human.is_(False)).limit(SENDS_PER_CYCLE))).all():
                if ch.draft_for_ts != ch.last_ts:
                    continue  # пришло новое сообщение — черновик устарел
                try:
                    await send_chat(session, client, ch, "auto")
                    sent += 1
                except (ValueError, RuntimeError) as e:
                    if isinstance(e, RateLimited):
                        raise
                    ch.status, ch.note = "error", str(e)[:500]
                await session.commit()
    except RateLimited as e:
        out["limited"] = str(e)
    out["sent"] = sent
    out["limits"] = dict(wb_client.seen)
    await session.commit()
    return out


async def run_all():
    from .db import Session
    async with Session() as session:
        ids = (await session.scalars(select(Seller.id))).all()
    for sid in ids:
        async with LOCK, Session() as session:
            seller = await session.get(Seller, sid)
            try:
                r = await run(session, seller)
                log.info("comms seller %s: %s", sid, r)
            except Exception:
                log.exception("comms, seller %s", sid)
