"""Обновление СТАРОЙ схемы cap_pauses (до #235: без state, без уникальности). Синтетика, WB подменён."""
import sqlite3
from datetime import datetime, timezone

from sqlalchemy import create_engine, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app import runner
from app.cap_migration import migrate_cap_pauses, rollback_cap_pauses
from app.models import CapPause, Item, Product, Seller
from test_money import FakeWB, _n, env, run  # noqa: F401  (env — фикстура)

OLD = ("CREATE TABLE cap_pauses (id INTEGER PRIMARY KEY, seller_id INTEGER, advert_id BIGINT, day VARCHAR(10), "
       "resumed BOOLEAN DEFAULT 0, error TEXT, created_at DATETIME)")


def old_db(tmp_path, rows):
    path = tmp_path / "old.db"
    c = sqlite3.connect(path)
    c.execute(OLD)
    for r in rows:  # (id, seller, advert, day, resumed, error)
        c.execute("INSERT INTO cap_pauses (id, seller_id, advert_id, day, resumed, error) VALUES (?,?,?,?,?,?)", r)
    c.commit()
    c.close()
    return create_engine(f"sqlite:///{path}")


def rows(eng):
    with eng.connect() as c:
        return [tuple(r) for r in c.execute(text(
            "SELECT id, seller_id, advert_id, day, resumed, state, error FROM cap_pauses ORDER BY id"))]


def migrate(eng):
    with eng.begin() as c:
        migrate_cap_pauses(c)


def test_old_error_row_becomes_ambiguous_not_confirmed(tmp_path):
    eng = old_db(tmp_path, [(1, 1, 7, "2026-12-01", 0, "pause failed")])
    migrate(eng)
    (r,) = rows(eng)
    assert r[5] == "ambiguous" and r[4] == 0 and r[6] == "pause failed"  # ошибка сохранена, права на запуск нет


def test_old_resumed_stays_resumed_and_restart_changes_nothing(tmp_path):
    eng = old_db(tmp_path, [(1, 1, 7, "2026-12-01", 1, None), (2, 1, 8, "2026-12-01", 0, None)])
    migrate(eng)
    first = rows(eng)
    assert first[0][5] == "resumed" and first[1][5] == "ambiguous"
    migrate(eng)  # повторный перезапуск
    assert rows(eng) == first


def test_new_confirmed_pause_survives_second_migration(tmp_path):
    eng = old_db(tmp_path, [])
    migrate(eng)
    with eng.begin() as c:  # новая подтверждённая пауза после обновления
        c.execute(text("INSERT INTO cap_pauses (id, seller_id, advert_id, day, resumed, state) "
                       "VALUES (5, 1, 7, '2026-12-02', 0, 'confirmed')"))
    migrate(eng)
    assert rows(eng)[0][5] == "confirmed"


def test_duplicates_merge_without_failure_and_history_kept(tmp_path):
    eng = old_db(tmp_path, [
        (1, 1, 7, "2026-12-01", 0, "pause failed"), (2, 1, 7, "2026-12-01", 0, None),   # конфликт без запуска
        (3, 1, 8, "2026-12-01", 0, None), (4, 1, 8, "2026-12-01", 1, None),              # одна уже запущена
        (5, 2, 7, "2026-12-01", 0, None), (6, 1, 7, "2026-12-02", 0, None),              # другой магазин и сутки — не трогаем
    ])
    migrate(eng)  # не падает на UNIQUE
    got = {(r[1], r[2], r[3]): r for r in rows(eng)}
    assert len(got) == 4 and len(rows(eng)) == 4
    assert got[(1, 7, "2026-12-01")][5] == "ambiguous" and got[(1, 7, "2026-12-01")][4] == 0
    assert got[(1, 8, "2026-12-01")][5] == "resumed" and got[(1, 8, "2026-12-01")][4] == 1
    assert got[(2, 7, "2026-12-01")][5] == "ambiguous" and got[(1, 7, "2026-12-02")][5] == "ambiguous"
    with eng.connect() as c:  # история сохранена
        assert c.execute(text("SELECT count(*) FROM cap_pauses_archive")).scalar() == 4
    before = rows(eng)
    migrate(eng)  # две миграции подряд
    assert rows(eng) == before


def test_conflicting_states_resolve_to_ambiguous(tmp_path):
    eng = old_db(tmp_path, [])
    with eng.begin() as c:
        c.execute(text("ALTER TABLE cap_pauses ADD COLUMN state VARCHAR(12)"))
        for i, st in ((1, "confirmed"), (2, "failed")):
            c.execute(text("INSERT INTO cap_pauses (id, seller_id, advert_id, day, resumed, state) "
                           "VALUES (:i, 1, 7, '2026-12-01', 0, :s)"), {"i": i, "s": st})
    migrate(eng)
    (r,) = rows(eng)
    assert r[5] == "ambiguous"


def test_rollback_restores_original_rows(tmp_path):
    src = [(1, 1, 7, "2026-12-01", 0, "pause failed"), (2, 1, 7, "2026-12-01", 1, None)]
    eng = old_db(tmp_path, src)
    migrate(eng)
    with eng.begin() as c:
        rollback_cap_pauses(c)
    got = [(r[0], r[1], r[2], r[3], r[4], r[6]) for r in rows(eng)]
    assert got == [(1, 1, 7, "2026-12-01", 0, "pause failed"), (2, 1, 7, "2026-12-01", 1, None)]
    migrate(eng)  # и снова вперёд
    assert len(rows(eng)) == 1


def test_updated_old_schema_never_starts_user_paused_campaign(env, tmp_path):
    """Вчерашняя старая запись с ошибкой; пользователь сам остановил кампанию (статус 11), ИИ включён, бюджет 100, расход 0 из 1500."""
    maker, _ = env
    eng = old_db(tmp_path, [(1, 1, 1, "2000-01-01", 0, "pause failed")])
    migrate(eng)
    with eng.connect() as c:
        old = c.execute(text("SELECT seller_id, advert_id, day, resumed, error, state, attempts FROM cap_pauses")).one()

    async def go():
        async with maker() as s:
            seller = Seller(name="Т", token_enc="x", autopilot=True, daily_cap=1500)
            s.add(seller)
            await s.flush()
            s.add(Product(seller_id=seller.id, nm_id=10, ai_enabled=True, margin=300))
            s.add(Item(seller_id=seller.id, advert_id=1, nm_id=10, placement="combined", status=11, payment_type="cpm",
                       bid=500.0, spend_today=0.0, spend_day=runner.msk_now().date().isoformat(),
                       spend_at=datetime.now(timezone.utc)))
            s.add(CapPause(seller_id=seller.id, advert_id=1, day=old[2], resumed=bool(old[3]), error=old[4],
                           state=old[5], attempts=old[6]))
            await s.commit()
            FakeWB.status = {1: 11}
            await runner.enforce_cap(s, seller)
            await runner.enforce_cap(s, seller)
    run(go())
    assert old[5] == "ambiguous" and _n("start") == 0
