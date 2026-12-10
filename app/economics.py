"""Юнит-экономика товара и ДРР от себестоимости. Чистая логика без сети и БД.

По финансовому отчёту WB за период на единицу проданного товара:
  цена            = выручка по цене покупателя / (продажи − возвраты)
  к перечислению  = сколько WB перечислил / штуки
  расходы WB      = логистика + возмещение перевозки + хранение + приёмка + штрафы (на штуку)
  маржа до рекламы = к перечислению − расходы WB − себестоимость − налоги с оборота (УСН «Доходы», НДС)
  ДРР безубыточности = маржа до рекламы / цена: при таком ДРР реклама съедает всю прибыль
  рекомендуемый ДРР  = ДРР безубыточности × доля прибыли, которую отдаём рекламе

Удержания (deduction) в юнит-экономику не входят: при оплате рекламы с баланса WB списывает её
удержаниями, а реклама и так учитывается отдельно (см. docs/backlog.md, пункт 2).
"""
from typing import Optional

from . import taxes

UNIT_COSTS = ("logistics", "rebill", "storage", "acceptance", "penalty")
MIN_UNITS = 3  # меньше — цена и расходы на единицу слишком случайны


def unit_economics(p: dict, cost: Optional[float], profit_share: float, tax: Optional[dict] = None) -> dict:
    """p — строка товара из finance.profit_report. Возвращает показатели на единицу.

    Поля None, если посчитать нельзя: мало продаж или не указана себестоимость.
    """
    n = p.get("net_qty") or 0
    out = {"units": n, "price": None, "for_pay_unit": None, "wb_costs_unit": None, "cost_price": cost,
           "margin_unit": None, "margin_pct": None, "breakeven_drr": None, "recommended_drr": None,
           "tax_unit": None, "gross_unit": None, "reason": None}
    if n < MIN_UNITS:
        out["reason"] = f"Мало продаж за период ({n} шт.): экономику не считаю"
        return out
    price = p["revenue"] / n
    for_pay = p["for_pay"] / n
    wb_costs = sum(p.get(k) or 0.0 for k in UNIT_COSTS) / n
    t, v = taxes.turnover(tax, price, for_pay)  # налоги с оборота на единицу: УСН «Доходы» и НДС
    out.update(price=round(price, 2), for_pay_unit=round(for_pay, 2), wb_costs_unit=round(wb_costs, 2),
               tax_unit=round(t + v, 2),
               # остаётся с единицы до себестоимости и рекламы — для прибыли в отчётах, когда себестоимость не указана.
               # Движок ставок её НЕ берёт: без себестоимости предельный ДРР не считаем
               gross_unit=round(for_pay - wb_costs - t - v, 2))
    if cost is None:
        out["reason"] = "Не указана себестоимость"
        return out
    margin = for_pay - wb_costs - cost - t - v
    out["margin_unit"] = round(margin, 2)
    if price > 0:
        out["margin_pct"] = round(margin / price * 100, 1)
        breakeven = max(0.0, margin / price * 100)
        out["breakeven_drr"] = round(breakeven, 1)
        out["recommended_drr"] = round(breakeven * max(0.0, min(100.0, profit_share)) / 100, 1)
    if margin <= 0:
        out["reason"] = "Убыточен ещё до рекламы: реклама только увеличит убыток"
    return out


def target_drr(econ: dict, manual: Optional[float]) -> tuple[Optional[float], str]:
    """Цель ДРР для товара и откуда она взялась."""
    if manual is not None:
        return manual, "задана вручную"
    if econ.get("recommended_drr") is not None:
        return econ["recommended_drr"], "от себестоимости"
    return None, econ.get("reason") or "нет данных"
