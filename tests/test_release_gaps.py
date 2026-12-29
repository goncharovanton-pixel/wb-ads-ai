"""Неполные данные не выдаются за полные: догрузка истории рекламы и план поставок (agents-hq#317, #335)."""
from harness import scenario


def test_backfill_with_missing_campaign_leaves_days_incomplete(tmp_path):
    scenario(tmp_path, r'''
        from app import ad_history, coverage, db

        async def go():
            async with db.Session() as s:
                await ad_history.store(s, 1, [{"advertId": 1, "days": []}], [1, 2], [], "2026-01-01", "2026-01-03",
                                       "2026-03-01", backfill=True)
                await ad_history.store(s, 1, [{"advertId": 1, "days": []}], [1], [], "2026-01-04", "2026-01-05",
                                       "2026-03-01", backfill=True)
                known, gaps = await coverage.known_days(s, 1, "ads", "2026-01-01", "2026-01-05")
                assert known == {"2026-01-04", "2026-01-05"}, (known, gaps)
                assert "части кампаний (1)" in gaps["2026-01-02"], gaps
        asyncio.run(go())
    ''')


def test_supply_plan_flags_unloaded_days_and_proposes_nothing(tmp_path):
    scenario(tmp_path, r'''
        from datetime import timedelta
        from app import coverage, db, runner

        today = runner.msk_now().date()

        from sqlalchemy import delete
        from app.models import DataDay

        lost = (today - timedelta(days=5)).isoformat()

        async def drop():
            async with db.Session() as s:
                await s.execute(delete(DataDay).where(DataDay.seller_id == 1, DataDay.source == "sales", DataDay.day == lost))
                await s.commit()

        # стенд отмечает полными все закрытые сутки: пометки нет, идущие сутки пробелом не считаются
        assert get("/api/sellers/1/supply")["gaps"] is None
        asyncio.run(drop())
        assert get("/api/sellers/1/supply")["gaps"].startswith("не загружено")
        r = c.post("/api/sellers/1/supply-requests/propose", headers=O)
        assert r.status_code == 200 and r.json() == {"count": 0, "qty": 0}, r.text
    ''')
