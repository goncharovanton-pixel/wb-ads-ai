"""Перенос старой таблицы cap_pauses (пауза по потолку расхода) на текущую схему.

Принципы:
- Старая запись не доказывает, что кампанию остановил именно сервис: раньше «успех вызова» считался подтверждением.
  Поэтому невозобновлённые старые записи получают состояние ambiguous — сервис САМ их не запускает.
  Уже возобновлённые (resumed) остаются resumed — повторного запуска нет.
- Дубли (seller_id, advert_id, day) схлопываются в одну запись безопасно: любая неопределённость → ambiguous,
  «уже запущена» (resumed) побеждает. Исходные строки сохраняются в cap_pauses_archive — миграция обратима.
- Повторный запуск ничего не меняет (идемпотентность): перенос состояний идёт только при добавлении колонки state,
  схлопывание — только пока нет уникального индекса.
"""
from sqlalchemy import inspect, text

INDEX = "uq_cap_pause_day"
ARCHIVE = "cap_pauses_archive"
LEGACY_NOTE = "перенесено из старой схемы: остановку сервисом подтвердить нельзя"
COLS = ("seller_id", "advert_id", "day", "resumed", "error", "state", "attempts", "updated_at", "created_at")


def _bool(v) -> bool:
    return v in (True, 1) or (isinstance(v, str) and v.strip().lower() in ("1", "t", "true"))


def _merged_state(rows) -> str:
    states = {"resumed" if _bool(r["resumed"]) else r["state"] for r in rows}
    if "resumed" in states:
        return "resumed"  # хоть одна уже запущена — повторный запуск недопустим
    return states.pop() if len(states) == 1 else "ambiguous"


def migrate_cap_pauses(conn) -> None:
    insp = inspect(conn)
    if "cap_pauses" not in insp.get_table_names():
        return
    have = {c["name"] for c in insp.get_columns("cap_pauses")}
    if "state" not in have:  # старая схема: состояние неизвестно → безопасное ambiguous
        conn.execute(text("ALTER TABLE cap_pauses ADD COLUMN state VARCHAR(12) DEFAULT 'ambiguous'"))
        conn.execute(text("UPDATE cap_pauses SET state = 'ambiguous'"))
        for r in conn.execute(text("SELECT id, resumed, error FROM cap_pauses")).mappings().all():
            if _bool(r["resumed"]):
                conn.execute(text("UPDATE cap_pauses SET state = 'resumed' WHERE id = :i"), {"i": r["id"]})
            elif not (r["error"] or "").strip():
                conn.execute(text("UPDATE cap_pauses SET error = :e WHERE id = :i"), {"e": LEGACY_NOTE, "i": r["id"]})
    if "attempts" not in have:
        conn.execute(text("ALTER TABLE cap_pauses ADD COLUMN attempts INTEGER DEFAULT 1"))
    if "updated_at" not in have:
        conn.execute(text("ALTER TABLE cap_pauses ADD COLUMN updated_at DATETIME"))
    indexes = {i["name"] for i in inspect(conn).get_indexes("cap_pauses")}
    if INDEX not in indexes:
        _dedupe(conn)
        conn.execute(text(f"CREATE UNIQUE INDEX IF NOT EXISTS {INDEX} ON cap_pauses (seller_id, advert_id, day)"))


def _dedupe(conn) -> None:
    rows = conn.execute(text("SELECT id, " + ", ".join(COLS) + " FROM cap_pauses ORDER BY id")).mappings().all()
    groups: dict = {}
    for r in rows:
        groups.setdefault((r["seller_id"], r["advert_id"], r["day"]), []).append(dict(r))
    dups = [g for g in groups.values() if len(g) > 1]
    if not dups:
        return
    conn.execute(text(
        f"CREATE TABLE IF NOT EXISTS {ARCHIVE} (cp_id INTEGER NOT NULL, role VARCHAR(16) NOT NULL, survivor_id INTEGER, "
        + ", ".join(f"{c} {t}" for c, t in (
            ("seller_id", "INTEGER"), ("advert_id", "BIGINT"), ("day", "VARCHAR(10)"), ("resumed", "BOOLEAN"),
            ("error", "TEXT"), ("state", "VARCHAR(12)"), ("attempts", "INTEGER"), ("updated_at", "DATETIME"),
            ("created_at", "DATETIME")))
        + ", PRIMARY KEY (cp_id, role))"))
    cols = ", ".join(COLS)
    marks = ", ".join(f":{c}" for c in COLS)
    for g in dups:
        keep = g[0]  # меньший id
        for r in g:
            conn.execute(text(f"INSERT INTO {ARCHIVE} (cp_id, role, survivor_id, {cols}) VALUES (:cp_id, :role, :sid, {marks})"),
                         {**{c: r[c] for c in COLS}, "cp_id": r["id"], "sid": keep["id"],
                          "role": "survivor" if r is keep else "removed"})
        state = _merged_state(g)
        errors = [r["error"] for r in g if (r["error"] or "").strip()]
        err = (errors[0] if errors else None) if state != "resumed" else None
        conn.execute(text("UPDATE cap_pauses SET state = :s, resumed = :r, error = :e, attempts = :a WHERE id = :i"),
                     {"s": state, "r": state == "resumed", "e": err, "a": max((r["attempts"] or 0) for r in g),
                      "i": keep["id"]})
        for r in g[1:]:
            conn.execute(text("DELETE FROM cap_pauses WHERE id = :i"), {"i": r["id"]})


def rollback_cap_pauses(conn) -> None:
    """Возвращает строки, схлопнутые migrate_cap_pauses, и снимает уникальный индекс (колонки остаются)."""
    insp = inspect(conn)
    conn.execute(text(f"DROP INDEX IF EXISTS {INDEX}"))
    if ARCHIVE not in insp.get_table_names():
        return
    cols = ", ".join(COLS)
    marks = ", ".join(f":{c}" for c in COLS)
    for r in conn.execute(text(f"SELECT cp_id, role, {cols} FROM {ARCHIVE} ORDER BY cp_id")).mappings().all():
        vals = {c: r[c] for c in COLS}
        if r["role"] == "survivor":
            conn.execute(text("UPDATE cap_pauses SET resumed = :resumed, error = :error, state = :state, attempts = :attempts "
                              "WHERE id = :i"), {**vals, "i": r["cp_id"]})
        else:
            conn.execute(text(f"INSERT INTO cap_pauses (id, {cols}) VALUES (:i, {marks})"), {**vals, "i": r["cp_id"]})
    conn.execute(text(f"DROP TABLE {ARCHIVE}"))
