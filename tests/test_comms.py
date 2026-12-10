"""Отзывы и чаты: разбор, проверка ответа ИИ, правила автоответа."""
from datetime import datetime, timezone

from app import comms


def test_parse_feedback_and_event():
    f = {"id": "abc", "text": "Отличные коробки", "productValuation": 5, "userName": "Анна", "createdDate": "2026-12-07T10:00:00Z",
         "productDetails": {"nmId": 1, "productName": "Коробка", "supplierArticle": "7-7-6-200"}, "photoLinks": [{}]}
    r = comms.parse_feedback(f)
    assert r["rating"] == 5 and r["nm_id"] == 1 and r["has_media"] and r["article"] == "7-7-6-200" and not r["answered"]
    assert comms.parse_feedback({"text": "без id"}) is None
    e = comms.parse_event({"chatID": "c1", "eventID": "e1", "eventType": "message", "sender": "client",
                           "message": {"text": "Где заказ?"}, "addTimestamp": 1765000000000, "clientName": "Иван"})
    assert e["sender"] == "client" and e["ts"] == 1765000000000 and e["text"] == "Где заказ?"
    assert comms.parse_event({"chatID": "c1", "eventType": "refund"}) is None


def test_reply_checks_and_auto_rules():
    assert comms.check_reply("  Спасибо за отзыв!  ", 5000) == ("Спасибо за отзыв!", None)
    assert comms.check_reply("Пишите в telegram @shop", 5000)[1]
    assert comms.check_reply("Звоните +7 (999) 123-45-67", 5000)[1]
    assert comms.check_reply("x" * 1200, 1000)[1]
    assert comms.auto_ok("review", 5, 4, False, True)[0] and not comms.auto_ok("review", 3, 4, False, True)[0]
    assert not comms.auto_ok("review", 5, 4, True, True)[0] and not comms.auto_ok("question", None, 4, False, True)[0]
    now = datetime(2026, 12, 8, tzinfo=timezone.utc)
    assert comms.recent("2026-12-01T00:00:00Z", 30, now) and not comms.recent("2026-10-01T00:00:00Z", 30, now)
