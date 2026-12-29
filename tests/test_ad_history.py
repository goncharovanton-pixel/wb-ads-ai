"""P0 #214, п. 6: история рекламы по кампании/товару/дню переживает смену статуса 9 → 7, пропуски и повтор импорта."""
import asyncio
import sqlite3

from sqlalchemy import create_engine, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app import parsing
from app.ad_history import import_campaign_days, rollback_ad_history, snapshot_legacy_ad_days
from app.models import AdCampaignDay, AdDay, Base, Seller


def run(c):
    return asyncio.run(c)


def raw(advert, day, nm, spend):
    return {"advertId": advert, "days": [{"date": day, "apps": [{"nms": [{"nmId": nm, "sum": spend, "views": 10}]}]}]}


def setup(tmp_path):
    eng = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/a.db")

    async def init():
        async with eng.begin() as c:
            await c.run_sync(Base.metadata.create_all)
        m = async_sessionmaker(eng, expire_on_commit=False)
        async with m() as s:
            s.add(Seller(name="Т", token_enc="x"))
            await s.commit()
        return m
    return run(init())


async def imp(m, payload):
    async with m() as s:
        await import_campaign_days(s, 1, parsing.ad_campaign_days(payload))
        await s.commit()


async def total(m, day="2026-12-27", nm=10):
    async with m() as s:
        r = (await s.scalars(select(AdDay).where(AdDay.day == day, AdDay.nm_id == nm))).all()
        return [x.spend for x in r]


def test_status_9_to_7_keeps_yesterday_300(tmp_path):
    m = setup(tmp_path)

    async def go():
        await imp(m, [raw(1, "2026-12-27", 10, 100), raw(2, "2026-12-27", 10, 200)])
        assert await total(m) == [300]
        await imp(m, [raw(1, "2026-12-27", 10, 100)])  # кампания 2 ушла из списка (7): в ответе её нет
        assert await total(m) == [300]
        await imp(m, [raw(1, "2026-12-27", 10, 100)])  # повтор импорта — без двойного счёта
        assert await total(m) == [300]
        await imp(m, [])  # пустой ответ — без обнуления
        assert await total(m) == [300]
        await imp(m, [raw(1, "2026-12-28", 10, 40)])  # новый день, пропуск вчерашнего в ответе
        assert await total(m) == [300] and await total(m, "2026-12-28") == [40]
    run(go())


def test_legacy_aggregate_kept_without_double_count(tmp_path):
    p = tmp_path / "l.db"
    c = sqlite3.connect(p)
    c.execute("CREATE TABLE ad_days (id INTEGER PRIMARY KEY, seller_id INT, nm_id BIGINT, day VARCHAR(10), spend FLOAT, "
              "views INT DEFAULT 0, clicks INT DEFAULT 0, orders INT DEFAULT 0, atbs INT DEFAULT 0, order_sum FLOAT DEFAULT 0)")
    c.execute("INSERT INTO ad_days (seller_id, nm_id, day, spend) VALUES (1, 10, '2026-12-27', 300)")
    c.commit(); c.close()
    sync = create_engine(f"sqlite:///{p}")
    from sqlalchemy.ext.asyncio import AsyncEngine  # noqa: F401
    with sync.begin() as conn:
        Base.metadata.create_all(conn)  # новые таблицы рядом со старой ad_days
        snapshot_legacy_ad_days(conn)
        snapshot_legacy_ad_days(conn)  # дважды подряд — один снимок
        assert conn.execute(text("SELECT count(*) FROM ad_days_legacy")).scalar() == 1
    m = async_sessionmaker(create_async_engine(f"sqlite+aiosqlite:///{p}"), expire_on_commit=False)

    async def go():
        async with m() as s:
            s.add(Seller(id=1, name="Т", token_enc="x"))
            await s.commit()
        await imp(m, [raw(1, "2026-12-27", 10, 100)])  # из 300 известно 100 по кампании 1
        assert await total(m) == [300]
        await imp(m, [raw(1, "2026-12-27", 10, 100)])
        assert await total(m) == [300]
        await imp(m, [raw(1, "2026-12-27", 10, 150)])  # данные кампании выросли — растёт и итог
        assert await total(m) == [300]  # 150 + остаток 150 ≤ 300: не больше старого агрегата
        await imp(m, [raw(1, "2026-12-27", 10, 350)])
        assert await total(m) == [350]
    run(go())
    with sync.begin() as conn:  # откат: старые агрегаты на месте
        rollback_ad_history(conn)
        assert conn.execute(text("SELECT spend FROM ad_days")).scalar() == 350
        assert conn.execute(text("SELECT name FROM sqlite_master WHERE name='ad_campaign_days'")).first() is None


def test_other_shop_and_nm_not_mixed(tmp_path):
    m = setup(tmp_path)

    async def go():
        await imp(m, [raw(1, "2026-12-27", 10, 100), raw(1, "2026-12-27", 11, 5)])
        assert await total(m) == [100] and await total(m, nm=11) == [5]
        async with m() as s:
            assert len((await s.scalars(select(AdCampaignDay))).all()) == 2
    run(go())
