"""История себестоимости: каждая цена действует со своей даты до следующей записи.

Прошлые дни считаются по той себестоимости, что действовала тогда: подорожание сырья в декабре
не меняет прибыль ноября. Дни раньше первой записи считаются по первой (самой ранней) цене —
иначе, указав себестоимость сегодня, вся история осталась бы без прибыли.
"""
from bisect import bisect_right
from typing import Iterable, Optional


class CostBook:
    def __init__(self, entries: Iterable[tuple[int, str, float]] = ()):
        """entries — (nm_id, действует с YYYY-MM-DD, себестоимость единицы)."""
        by_nm: dict[int, dict[str, float]] = {}
        for nm, valid_from, cost in entries:
            by_nm.setdefault(nm, {})[valid_from] = cost
        self._days = {nm: sorted(v) for nm, v in by_nm.items()}
        self._costs = {nm: [by_nm[nm][d] for d in days] for nm, days in self._days.items()}

    def at(self, nm_id: int, day: str) -> Optional[float]:
        days = self._days.get(nm_id)
        if not days:
            return None
        i = bisect_right(days, day) - 1
        return self._costs[nm_id][max(i, 0)]

    def current(self, nm_id: int, today: str) -> Optional[float]:
        return self.at(nm_id, today)

    def __contains__(self, nm_id: int) -> bool:
        return nm_id in self._days

    def get(self, nm_id: int, default=None):  # совместимость со словарём «товар -> себестоимость»
        days = self._days.get(nm_id)
        return self._costs[nm_id][-1] if days else default
