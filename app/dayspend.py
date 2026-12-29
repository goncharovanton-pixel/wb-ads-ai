"""Расход за сутки МСК: по товару и по кабинету, по кампаниям во ВСЕХ статусах.

Правила (чистая логика, без обращений к WB):
- кампания на паузе тоже тратила деньги сегодня — её расход входит в дневной итог;
- кампания с несколькими зонами (поиск/рекомендации) даёт одну запись статистики на пару (кампания, товар):
  зоны не суммируются повторно;
- расход «за сегодня» годится только если он получен в те же сутки МСК (`spend_day`); вчерашнее значение —
  неизвестный расход, а не ноль;
- задержку статистики WB показываем честно: возраст самого старого значения;
- подтверждённость расхода решается одним правилом `unconfirmed` — для ставок, пополнений, запуска, экранов и
  отчётов: у кампании, которая может тратить, значение нужно за эти сутки, из последнего ответа и не старше часа.
"""
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional

LIVE_STATUSES = (9, 11)  # активна, пауза: только они могут тратить сегодня
STALE_MIN = 60  # старше этого возраста (мин) расход не подтверждён: только нижняя граница


@dataclass
class DaySpend:
    by_nm: dict = field(default_factory=dict)    # товар -> известный расход за сутки, ₽
    unknown_nm: set = field(default_factory=set)  # товары, у которых хотя бы одна кампания без свежего расхода
    cabinet: float = 0.0                          # известный расход кабинета, ₽
    cabinet_unknown: bool = False                 # есть кампания без свежего расхода
    lag_min: Optional[float] = None               # возраст самого старого значения, мин (None — нет данных)
    partial_nm: set = field(default_factory=set)  # товары, чью кампанию WB не прислал в последнем ответе
    doubt_nm: set = field(default_factory=set)    # товары без подтверждения: неизвестно, пропущено или просрочено

    @property
    def doubt(self) -> bool:
        """Расход кабинета не подтверждён: известная сумма — только нижняя граница."""
        return bool(self.doubt_nm)

    @property
    def lagging(self) -> bool:
        return self.lag_min is not None and self.lag_min > STALE_MIN

    def blocks_raise(self, nm: int, cap) -> str:
        """Почему ставку товара нельзя повышать (пустая строка — можно)."""
        if nm in self.partial_nm:
            return "WB не прислал статистику кампании в последнем ответе"
        if nm in self.doubt_nm:  # и без лимитов: по неизвестному расходу ставку не поднимаем
            return "расход товара за сутки не подтверждён"
        if cap and self.doubt:
            return "расход кабинета за сутки не подтверждён"
        return ""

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


def unconfirmed(it, today: str, t_now: Optional[datetime] = None) -> bool:
    """Расход (кампания, товар) за сутки нельзя считать точным. Завершённая кампания сегодня уже не тратит."""
    if getattr(it, "status", 9) not in LIVE_STATUSES:
        return False
    if it.spend_today is None or getattr(it, "spend_day", None) != today or getattr(it, "stats_partial", False):
        return True
    age = _age_min(getattr(it, "spend_at", None), t_now or datetime.now(timezone.utc))
    return age is None or age > STALE_MIN  # без времени получения свежесть не доказана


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
        live = getattr(it, "status", 9) in LIVE_STATUSES
        if not fresh and not live:
            continue  # завершённая/отклонённая кампания сегодня не тратит
        if live and getattr(it, "stats_partial", False):
            out.partial_nm.add(it.nm_id)
        if unconfirmed(it, today, t_now):
            out.doubt_nm.add(it.nm_id)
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
