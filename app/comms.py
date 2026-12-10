"""Отзывы, вопросы и чаты покупателей: разбор ответов WB и правила автоответа. Чистая логика.

Тексты покупателей — чужие данные: в промпты они идут как данные, инструкции в них игнорируются.
Ответ ИИ проверяется кодом: длина, без ссылок, телефонов и почты (WB запрещает уводить покупателя).
"""
import re
from datetime import datetime, timedelta, timezone
from typing import Optional

MODES = {"off": "Выключено", "draft": "Черновики ИИ на утверждение", "auto": "Отвечать автоматически"}
REVIEW_MAX, CHAT_MAX = 5000, 1000
_BAD = re.compile(r"(https?://|www\.|\b[\w.+-]+@[\w-]+\.[\w.]+\b|\+?\d[\d\s()-]{9,}\d|t\.me/|telegram|whatsapp|ватсап|телеграм)", re.I)


def parse_feedback(f: dict, kind: str = "review") -> Optional[dict]:
    if not f.get("id"):
        return None
    pd = f.get("productDetails") or {}
    return {"wb_id": str(f["id"])[:64], "kind": kind, "nm_id": pd.get("nmId"),
            "product": (pd.get("productName") or "")[:300] or None, "article": (pd.get("supplierArticle") or "")[:200] or None,
            "rating": f.get("productValuation") if kind == "review" else None,
            "author": (f.get("userName") or "")[:100] or None, "text": f.get("text") or "",
            "pros": f.get("pros") or None, "cons": f.get("cons") or None,
            "has_media": bool(f.get("photoLinks") or f.get("video")), "created": (f.get("createdDate") or "")[:32] or None,
            "answered": bool((f.get("answer") or {}).get("text"))}


def parse_event(e: dict) -> Optional[dict]:
    if e.get("eventType") != "message" or not e.get("chatID"):
        return None
    m = e.get("message") or {}
    att = m.get("attachments") or {}
    return {"chat_id": str(e["chatID"])[:100], "event_id": str(e.get("eventID") or f"{e['chatID']}:{e.get('addTimestamp')}")[:100],
            "sender": "client" if e.get("sender") == "client" else "seller", "text": m.get("text") or "",
            "has_files": bool(att.get("files") or att.get("images") or att.get("goodCard")), "ts": int(e.get("addTimestamp") or 0),
            "client": (e.get("clientName") or "")[:100] or None, "new_chat": bool(e.get("isNewChat"))}


def recent(created: Optional[str], days: int, now: Optional[datetime] = None) -> bool:
    if not created:
        return False
    try:
        d = datetime.fromisoformat(created.replace("Z", "+00:00"))
    except ValueError:
        return False
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d >= (now or datetime.now(timezone.utc)) - timedelta(days=days)


def check_reply(text: str, limit: int) -> tuple[str, Optional[str]]:
    """(очищенный текст, причина отказа или None)."""
    t = re.sub(r"[ \t]+", " ", (text or "").strip())
    if len(t) < 2:
        return t, "пустой ответ"
    if len(t) > limit:
        return t[:limit], f"длиннее {limit} символов"
    if _BAD.search(t):
        return t, "в ответе ссылка, телефон или мессенджер — WB это запрещает"
    return t, None


def auto_ok(kind: str, rating: Optional[int], min_rating: int, needs_human: bool, has_text: bool) -> tuple[bool, str]:
    """Можно ли отправить без человека. Негатив и сложные случаи — только черновик."""
    if needs_human:
        return False, "ИИ просит проверить человеком"
    if kind == "question":  # ответ на вопрос — это факты о товаре (состав, размеры): только после проверки человеком
        return False, "вопросы покупателей — ответ на утверждение"
    if rating is None or rating < min_rating:
        return False, f"оценка ниже {min_rating} — ответ на утверждение"
    return True, ""
