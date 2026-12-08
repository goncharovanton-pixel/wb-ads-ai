import pytest

from app import memory as m


def test_parse_notes_dedup_and_kinds():
    raw = 'Вот: [{"kind": "decision", "text": "XWAY отключили 08.12.", "nm_id": null},' \
          ' {"kind": "weird", "text": "80 % заказов со своего склада", "nm_id": "123"},' \
          ' {"kind": "rule", "text": "коротко"}, {"kind": "fact", "text": "Уже есть в памяти"}]'
    out = m.parse_notes(raw, ["уже есть в памяти."])
    assert [n["kind"] for n in out] == ["decision", "fact"]
    assert out[1]["nm_id"] == 123 and m.parse_notes("нет json", []) == []


def test_context_pinned_first_and_logs_short():
    notes = [{"id": 1, "kind": "fact", "text": "старое", "source": "ai"},
             {"id": 2, "kind": "rule", "text": "цены не ниже 990 ₽", "source": "owner", "pinned": True},
             {"id": 3, "kind": "decision", "text": "новое", "source": "owner"}]
    ctx = m.context(notes, [{"kind": "chat", "question": "q", "answer": "a " * 1000, "created_at": "2026-12-08 10:00"}])
    assert [n["text"] for n in ctx["notes"]] == ["цены не ниже 990 ₽", "новое", "старое"]
    assert ctx["notes"][0]["kind"] == "правило работы" and len(ctx["recent_work"][0]["answer"]) <= 501


def test_export_import_roundtrip():
    notes = [{"kind": "decision", "text": "XWAY отключили", "nm_id": None, "source": "owner", "pinned": True, "created_at": "2026-12-08"}]
    data = m.export_json("Магазин", notes, [], [])
    assert m.import_notes(data, []) == [{"kind": "decision", "text": "XWAY отключили", "nm_id": None, "pinned": True, "source": "import"}]
    assert m.import_notes(data, ["XWAY отключили"]) == []
    with pytest.raises(ValueError):
        m.import_notes({"notes": []}, [])
    md = m.export_markdown("Магазин", notes, [{"kind": "drr", "question": "Цели ДРР", "answer": "ответ", "model": "x"}], [])
    assert "## Решения владельца" in md and "📌 XWAY отключили" in md and "совет по ДРР" in md
