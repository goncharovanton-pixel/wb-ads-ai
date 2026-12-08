"""Налоги продавца с историей ставок. Чистая логика.

Режимы:
  usn6   — УСН «Доходы»: ставка × доход (обычно 6 %). Доход — реализация по цене продажи (позиция ФНС: комиссия
           WB — расход продавца) или поступления от WB (по выбору владельца).
  usn15  — УСН «Доходы минус расходы»: ставка × (доходы − расходы), но не меньше 1 % доходов.
  ausn8  — АУСН «Доходы»: 8 % дохода. НДС на АУСН не платится.
  ausn20 — АУСН «Доходы минус расходы»: 20 % прибыли, но не меньше 3 % доходов. НДС не платится.
  osno   — ОСНО: налог на прибыль (25 %). НДС — отдельно.
  none   — налоги не учитываются.
НДС (vat_rate): 22 % — основная ставка с 2026 г. (20 % — до 2026), 10 % — льготная для отдельных товаров,
5 % и 7 % — ставки для УСН без вычетов. Цена включает НДС: налог = база × ставка / (100 + ставка); доход для
УСН/АУСН берётся без НДС. Вычеты входящего НДС не учитываются — оценка сверху.

Налоги с оборота (УСН/АУСН «Доходы», НДС) считаются по дню продажи и уменьшают маржу единицы, а значит и ДРР
безубыточности. Налог с прибыли (УСН/АУСН «Доходы минус расходы», ОСНО) — на итог периода: реклама — расход,
поэтому ДРР безубыточности он не меняет. Страховые взносы, уменьшающие УСН «Доходы», не учитываются.
"""
from bisect import bisect_right
from typing import Iterable, Optional

MODES = {"none": "Не учитывать", "usn6": "УСН «Доходы»", "usn15": "УСН «Доходы минус расходы»",
         "ausn8": "АУСН «Доходы»", "ausn20": "АУСН «Доходы минус расходы»", "osno": "ОСНО (налог на прибыль)"}
DEFAULT_RATE = {"none": 0.0, "usn6": 6.0, "usn15": 15.0, "ausn8": 8.0, "ausn20": 20.0, "osno": 25.0}
ON_TURNOVER = ("usn6", "ausn8")
MIN_PCT = {"usn15": 1.0, "ausn20": 3.0, "osno": 0.0}  # минимальный налог, % доходов
NO_VAT = ("none", "ausn8", "ausn20")
VAT_RATES = {0: "без НДС", 5: "5 % — УСН", 7: "7 % — УСН", 10: "10 % — льготная", 20: "20 % — до 2026 г.",
             22: "22 % — основная"}
BASES = {"revenue": "реализация по финотчёту WB (цена продажи с СПП)", "for_pay": "поступления от WB (к перечислению)"}
HINTS = {
    "none": "Прибыль считается без налогов.",
    "usn6": "Ставка обычно 6 %, в ряде регионов ниже. Налог с каждой продажи — уменьшает маржу и безубыточный ДРР. "
            "Уменьшение на страховые взносы не учитываем.",
    "usn15": "Ставка обычно 15 %. Налог с прибыли за период, но не меньше 1 % доходов — платится и при убытке.",
    "ausn8": "Автоматизированная УСН: 8 % дохода, без страховых взносов за работников и без НДС.",
    "ausn20": "Автоматизированная УСН: 20 % прибыли, но не меньше 3 % доходов. Без НДС.",
    "osno": "Налог на прибыль 25 % на итог периода; НДС выберите отдельно (обычно 22 %).",
}
# режимы для сравнения на одном периоде: «сколько бы я платил»
PRESETS = [
    {"mode": "usn6", "rate": 6.0, "vat_rate": 0.0}, {"mode": "usn15", "rate": 15.0, "vat_rate": 0.0},
    {"mode": "ausn8", "rate": 8.0, "vat_rate": 0.0}, {"mode": "ausn20", "rate": 20.0, "vat_rate": 0.0},
    {"mode": "usn6", "rate": 6.0, "vat_rate": 5.0}, {"mode": "usn6", "rate": 6.0, "vat_rate": 7.0},
    {"mode": "usn15", "rate": 15.0, "vat_rate": 5.0}, {"mode": "usn15", "rate": 15.0, "vat_rate": 7.0},
    {"mode": "osno", "rate": 25.0, "vat_rate": 22.0},
]


def check(s: dict) -> Optional[str]:
    """Текст ошибки, если сочетание режима и НДС невозможно."""
    if s["mode"] in NO_VAT and s.get("vat_rate"):
        return "На АУСН НДС не платится — выберите «без НДС»" if s["mode"] != "none" else "Режим «не учитывать» — без НДС"
    if s.get("vat_rate") not in (None, *VAT_RATES):
        return "Ставка НДС: 0, 5, 7, 10, 20 или 22 %"
    return None


class TaxBook:
    def __init__(self, entries: Iterable[dict] = ()):
        self._items = sorted(entries, key=lambda e: e["valid_from"])
        self._days = [e["valid_from"] for e in self._items]

    def at(self, day: str) -> Optional[dict]:
        """Настройка, действующая в этот день. Раньше первой записи налоги не считаются."""
        i = bisect_right(self._days, day) - 1
        return self._items[i] if i >= 0 else None

    def __bool__(self):
        return bool(self._items)


def turnover(s: Optional[dict], revenue: float, for_pay: float) -> tuple[float, float]:
    """(УСН «Доходы», НДС) с суммы продаж. revenue — по цене продажи, for_pay — к перечислению."""
    if not s or s.get("mode") == "none":
        return 0.0, 0.0
    v = s.get("vat_rate") or 0.0
    vat = revenue * v / (100 + v) if v else 0.0
    tax = 0.0
    if s["mode"] in ON_TURNOVER:
        base = revenue if s.get("base", "revenue") == "revenue" else for_pay
        tax = base * 100 / (100 + v) * (s.get("rate") or 0) / 100
    return tax, vat


def on_profit(s: Optional[dict], profit: float, income: float) -> float:
    """Налог с прибыли за период: УСН 15 % (не меньше 1 % доходов), АУСН 20 % (не меньше 3 %), ОСНО."""
    if not s or s["mode"] not in MIN_PCT:
        return 0.0
    rate = (s.get("rate") or 0) / 100
    return max(rate * max(0.0, profit), MIN_PCT[s["mode"]] / 100 * max(0.0, income))


def label(s: Optional[dict]) -> str:
    if not s or s.get("mode") == "none":
        return "налоги не учитываются"
    out = f"{MODES[s['mode']]} {s.get('rate') or 0:g} %"
    if s.get("vat_rate"):
        out += f", НДС {s['vat_rate']:g} %"
    return out
