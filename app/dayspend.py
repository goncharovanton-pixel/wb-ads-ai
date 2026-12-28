"""Расход за сутки МСК: по товару и по кабинету, по кампаниям во ВСЕХ статусах.

Правила (чистая логика, без обращений к WB):
- кампания на паузе тоже тратила деньги сегодня — её расход входит в дневной итог;
- кампания с несколькими зонами (поиск/рекомендации) даёт одну запись статистики на пару (кампания, товар):
  зоны не суммируются повторно;
- расход «за сегодня» годится только если он получен в те же сутки МСК (`spend_day`); вчерашнее значение —
  неизвестный расход, а не ноль;
- задержку статистики WB показываем честно: возраст самого старого значения.
"""
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional

LIVE_STATUSES = (9, 11)  # активна, пауза: только они могут тратить сегодня
STALE_MIN = 60  # старше этого возраста (мин) расход помечаем как отстающий


@dataclass
class DaySpend:
    by_nm: dict = field(default_factory=dict)    # товар -> известный расход за сутки, ₽
    unknown_nm: set = field(default_factory=set)  # товары, у которых хотя бы одна кампания без свежего расхода
    cabinet: float = 0.0                          # известный расход кабинета, ₽
    cabinet_unknown: bool = False                 # есть кампания без свежего расхода
    lag_min: Optional[float] = None               # возраст самого старого значения, мин (None — нет данных)

    @property
    def lagging(self) -> bool:
        return self.lag_min is not None and self.lag_min > STALE_MIN

    def lag_note(self) -> str:
        if self.lag_min is None:
            return ""
        return f"статистика WB обновлена {self.lag_min:.0f} мин назад" + (" — отстаёт" if self.lagging else "")


def _age_min(at, t_now: datetime) -> Optional[float]:
    if at is None:
        return None
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    return max(0.0, (t_now - at).total_seconds() / 60)


def day_spend(items, today: str, t_now: Optional[datetime] = None) -> DaySpend:
    """items — строки Item кабинета любых статусов; today — YYYY-MM-DD по Москве."""
    t_now = t_now or datetime.now(timezone.utc)
    out, seen = DaySpend(), set()
    for it in items:
        key = (it.advert_id, it.nm_id)
        if key in seen:  # зоны одной кампании делят одну статистику
            continue
        seen.add(key)
        fresh = it.spend_today is not None and getattr(it, "spend_day", None) == today
        if not fresh and getattr(it, "status", 9) not in LIVE_STATUSES:
            continue  # завершённая/отклонённая кампания сегодня не тратит
        if not fresh:
            out.unknown_nm.add(it.nm_id)
            out.cabinet_unknown = True
            out.by_nm.setdefault(it.nm_id, 0.0)
            continue
        out.by_nm[it.nm_id] = out.by_nm.get(it.nm_id, 0.0) + (it.spend_today or 0.0)
        out.cabinet += it.spend_today or 0.0
        age = _age_min(getattr(it, "spend_at", None), t_now)
        if age is not None and (out.lag_min is None or age > out.lag_min):
            out.lag_min = age
    return out


def carry_spend(prev_spend, prev_day, prev_at, row, today: str, stamp):
    """Расход (кампания, товар) после очередного ответа WB -> (spend_today, spend_day, spend_at).

    row — запись из parsing.fullstats или None, если кампании в ответе нет (частичный ответ, пропуск).
    - запись есть: ноль — настоящий ноль; в течение суток расход не убывает, поэтому меньшее значение
      не затирает уже известное за эти сутки;
    - записи нет: ранее известный расход этих суток сохраняем вместе с его прежним временем (задержка видна),
      а если известного нет — расход неизвестен (None), а не ноль;
    - вчерашнее значение никогда не переносим."""
    if row is not None:
        val = float(row.get("spend_today") or 0.0)
        if prev_spend is not None and prev_day == today:
            val = max(val, float(prev_spend))
        return val, today, stamp
    if prev_spend is not None and prev_day == today:
        return float(prev_spend), prev_day, prev_at
    return None, None, None
