"""Цена от конкурентов. Чистая логика.

Цена на сайте WB уже со СПП: цена покупателя = цена продавца (после его скидки) × (1 − СПП). СПП в категории
обычно одинаковая для всех продавцов, поэтому цену конкурента без СПП можно оценить по нашей СПП категории:
    цена продавца конкурента ≈ цена на сайте / (1 − СПП категории).
Это оценка: WB может давать разным продавцам разную СПП.

Стратегии (цель — цена покупателя на сайте):
  below_min — дешевле самого дешёвого конкурента на offset (₽ или %);
  below_avg — дешевле средней цены конкурентов на offset;
  match_min — на уровне самого дешёвого;
  monitor   — только наблюдать, цену не предлагать.
Нижняя граница — экономика: цена, при которой маржа до рекламы покрывает цель ДРР и минимальную маржу
(min_margin_pct от цены). Без себестоимости границу посчитать нельзя — тогда цену не снижаем.
"""
from typing import Optional

from . import taxes

STRATEGIES = {"monitor": "Только наблюдать", "below_min": "Дешевле самого дешёвого",
              "below_avg": "Дешевле средней", "match_min": "Как у самого дешёвого"}


def unit_margin(price: float, econ: dict, tax: Optional[dict]) -> Optional[float]:
    """Маржа единицы до рекламы при цене продавца price (в ЛК, после нашей скидки).
    econ: pay_ratio (к перечислению / цена реализации), wb_costs_unit, cost, real_ratio (реализация / цена в ЛК).
    Реализация по финотчёту WB — цена продажи с учётом СПП: налог и выплата считаются от неё, не от цены в ЛК."""
    if econ.get("cost") is None or econ.get("pay_ratio") is None:
        return None
    real = price * econ.get("real_ratio", 1.0)
    for_pay = real * econ["pay_ratio"]
    t, v = taxes.turnover(tax, real, for_pay)
    return for_pay - (econ.get("wb_costs_unit") or 0) - econ["cost"] - t - v


def floor_price(econ: dict, tax: Optional[dict], drr_pct: float, min_margin_pct: float) -> Optional[float]:
    """Минимальная цена продавца: маржа(p) ≥ p × (ДРР + мин. маржа). Маржа линейна по цене — решаем точно."""
    m0, m1 = unit_margin(0.0, econ, tax), unit_margin(1000.0, econ, tax)
    if m0 is None:
        return None
    slope = (m1 - m0) / 1000 - (drr_pct + min_margin_pct) / 100  # прирост «маржа − требования» на рубль цены
    if slope <= 0:
        return None  # никакая цена не окупает требования
    return round(-m0 / slope, 0)


def recommend(our_price: Optional[float], spp: Optional[float], competitors: list[dict], rule: dict,
              econ: dict, tax: Optional[dict], drr_pct: float) -> dict:
    """our_price — наша цена продавца (после нашей скидки); competitors — [{site_price}]; rule — стратегия."""
    k = 1 - (spp or 0) / 100
    econ = {**econ, "real_ratio": econ.get("real_ratio", k)}  # реализация ≈ цена в ЛК × (1 − СПП)
    prices = [c["site_price"] for c in competitors if c.get("site_price")]
    out = {"strategy": rule.get("strategy") or "monitor", "our_price": our_price,
           "our_site_price": round(our_price * k) if our_price else None,
           "comp_min": min(prices) if prices else None, "comp_avg": round(sum(prices) / len(prices)) if prices else None,
           "comp_count": len(prices), "comp_min_seller": round(min(prices) / k) if prices and k > 0 else None,
           "floor": floor_price(econ, tax, drr_pct, rule.get("min_margin_pct") or 0),
           "price": None, "site_price": None, "margin": None, "margin_now": None, "change_pct": None, "reason": ""}
    if our_price:
        out["margin_now"] = _r(unit_margin(our_price, econ, tax))
    if out["strategy"] == "monitor":
        out["reason"] = "Стратегия «только наблюдать»"
        return out
    if not prices:
        out["reason"] = "Нет цен конкурентов: добавьте конкурентов и их цены с сайта"
        return out
    if not our_price or k <= 0:
        out["reason"] = "Нет нашей текущей цены (нет заказов за 7 дней) или СПП"
        return out
    base = out["comp_min"] if out["strategy"] in ("below_min", "match_min") else out["comp_avg"]
    target_site = base
    if out["strategy"] != "match_min":
        target_site = base - (rule.get("offset_rub") or 0) - base * (rule.get("offset_pct") or 0) / 100
    price = target_site / k  # цена продавца, при которой на сайте будет target_site
    reasons = [f"цель на сайте {target_site:.0f} ₽ = {'мин.' if base == out['comp_min'] else 'средняя'} у конкурентов {base:.0f} ₽"
               + (f" − отступ" if target_site != base else "")]
    if out["floor"] is None:
        if price < our_price:
            out["reason"] = ("Снижать цену не предлагаю: без себестоимости не знаю нижней границы. "
                             f"Для стратегии нужна цена продавца около {price:.0f} ₽ — укажите себестоимость, чтобы проверить, что это выгодно.")
            return out
    elif price < out["floor"]:
        price = out["floor"]
        reasons.append(f"упёрлись в нижнюю границу {out['floor']:.0f} ₽ (ДРР {drr_pct:g} % + мин. маржа "
                       f"{rule.get('min_margin_pct') or 0:g} %): конкурент дешевле, чем нам выгодно")
    if rule.get("max_price") and price > rule["max_price"]:
        price = rule["max_price"]
        reasons.append(f"не выше потолка {rule['max_price']:.0f} ₽")
    price = round(price)
    out.update(price=price, site_price=round(price * k), margin=_r(unit_margin(price, econ, tax)),
               change_pct=round((price - our_price) / our_price * 100, 1), reason="; ".join(reasons))
    return out


def _r(v):
    return round(v, 2) if v is not None else None
