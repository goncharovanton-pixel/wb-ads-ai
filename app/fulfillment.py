"""Свой склад (FBS) или склад WB (FBO/FBW): что выгоднее по каждому товару. Чистая логика, считает код.

На единицу проданного товара:
  FBS = комиссия FBS × цена + логистика FBS по тарифу + своя сборка заказа (fbs_cost_unit, настройка)
  FBO = комиссия FBW × цена + логистика со склада WB + хранение на WB + доставка до склада WB своими силами
  логистика  = тариф первого литра + тариф доп. литра × (объём − 1)   (коэффициенты складов уже в тарифах)
  хранение   = (тариф первого литра + доп. литра × (объём − 1)) в день × средний срок хранения;
               средний срок = половина запаса на WB (wb_cover_days) — партия продаётся равномерно
  выгода FBO = FBS − FBO на единицу; в месяц — на ту часть продаж, что сейчас идёт со своего склада

Тариф берётся медианный по складам WB (покупатели по всей стране), отдельно показан самый дешёвый склад.
Не учтено (поэтому ИИ называет это словами, а не цифрами): платная приёмка (метод WB отключён), возвраты,
рост конверсии и позиций при доставке со склада WB (обычно в пользу FBO), риск неликвида на WB.
"""
import statistics
from typing import Optional

MIN_PER_DAY = 0.3      # медленнее — на WB хранение и риск неликвида, советуем свой склад
MIN_SAVING_PCT = 2.0   # выгода меньше 2 % цены — разница в пределах погрешности, «без разницы»


def logistics(base: Optional[float], liter: Optional[float], volume: float) -> Optional[float]:
    if base is None:
        return None
    return base + (liter or 0.0) * max(0.0, volume - 1.0)


def _median(values: list[float]) -> Optional[float]:
    vals = [v for v in values if v is not None]
    return statistics.median(vals) if vals else None


def tariff_costs(tariffs: list[dict], volume: float) -> dict:
    """Логистика FBO/FBS и хранение в день для товара данного объёма: медиана по складам и самый дешёвый склад."""
    fbo = [(t["warehouse"], logistics(t.get("delivery_base"), t.get("delivery_liter"), volume)) for t in tariffs]
    fbo = [(w, v) for w, v in fbo if v is not None]
    fbs = [logistics(t.get("fbs_base"), t.get("fbs_liter"), volume) for t in tariffs]
    store = [logistics(t.get("storage_base"), t.get("storage_liter"), volume) for t in tariffs]
    best = min(fbo, key=lambda x: x[1]) if fbo else (None, None)
    return {"fbo": _median([v for _, v in fbo]), "fbo_best": best[1], "fbo_best_wh": best[0],
            "fbs": _median(fbs), "storage_day": _median(store)}


def compare(p: dict, commission: Optional[dict], tariffs: list[dict], params: dict) -> dict:
    """p: nm_id, article, subject, price, per_day, fbs_share (0–100), volume, volume_source, stock_wb, stock_mp,
    ship_to_wb, best_okrugs, logistics_fact (₽/шт. по финотчёту). commission: {fbs, fbw} в %.
    params: fbs_cost_unit, supply_cost_liter, wb_cover_days."""
    out = {k: p.get(k) for k in ("nm_id", "article", "subject", "price", "per_day", "fbs_share", "volume",
                                 "volume_source", "stock_wb", "stock_mp", "ship_to_wb", "best_okrugs", "logistics_fact")}
    out.update(fbs_unit=None, fbo_unit=None, saving_unit=None, saving_month=None, verdict="нет данных", why=[])
    missing = [name for name, ok in (("габаритов", p.get("volume")), ("цены", p.get("price")),
                                     ("комиссии по категории", commission and commission.get("fbs") is not None
                                      and commission.get("fbw") is not None), ("тарифов", tariffs)) if not ok]
    if missing:
        out["why"] = ["нет " + ", ".join(missing)]
        return out
    vol, price = float(p["volume"]), float(p["price"])
    t = tariff_costs(tariffs, vol)
    if t["fbo"] is None or t["fbs"] is None:
        out["why"] = ["в тарифах нет логистики для FBS или FBO"]
        return out
    cover = float(params.get("wb_cover_days") or 30)
    storage = (t["storage_day"] or 0.0) * cover / 2
    comm_fbs, comm_fbo = price * commission["fbs"] / 100, price * commission["fbw"] / 100
    own_fbs = float(params.get("fbs_cost_unit") or 0)
    to_wb = float(params.get("supply_cost_liter") or 0) * vol
    fbs_unit = comm_fbs + t["fbs"] + own_fbs
    fbo_unit = comm_fbo + t["fbo"] + storage + to_wb
    saving = fbs_unit - fbo_unit
    per_day = p.get("per_day") or 0.0
    fbs_part = (p.get("fbs_share") if p.get("fbs_share") is not None else 100.0) / 100
    out.update(
        fbs_unit=round(fbs_unit, 2), fbo_unit=round(fbo_unit, 2), saving_unit=round(saving, 2),
        saving_pct=round(saving / price * 100, 1) if price else None,
        saving_month=round(saving * per_day * 30 * fbs_part, 0),
        parts={"commission_fbs": round(comm_fbs, 2), "commission_fbo": round(comm_fbo, 2),
               "logistics_fbs": round(t["fbs"], 2), "logistics_fbo": round(t["fbo"], 2),
               "logistics_fbo_best": round(t["fbo_best"], 2) if t["fbo_best"] is not None else None,
               "best_warehouse": t["fbo_best_wh"], "storage": round(storage, 2), "to_wb": round(to_wb, 2),
               "own_fbs": round(own_fbs, 2), "commission_pct": {"fbs": commission["fbs"], "fbw": commission["fbw"]}})
    why = []
    if commission["fbs"] != commission["fbw"]:
        why.append(f"комиссия FBS {commission['fbs']:g} % против FBW {commission['fbw']:g} %")
    why.append(f"логистика FBS {t['fbs']:.0f} ₽, со склада WB {t['fbo']:.0f} ₽ (дешевле всего — {t['fbo_best_wh']}, {t['fbo_best']:.0f} ₽)")
    if storage:
        why.append(f"хранение на WB ≈ {storage:.0f} ₽ на штуку при запасе {cover:g} дней")
    if per_day < MIN_PER_DAY:
        out["verdict"] = "свой склад"
        why.append(f"продаётся медленно ({per_day:g} шт. в день): на WB будет долго лежать")
    elif abs(out["saving_pct"] or 0) < MIN_SAVING_PCT:
        out["verdict"] = "без разницы"
        why.append("разница меньше 2 % цены — решает скорость доставки, она в пользу склада WB")
    elif saving > 0:
        out["verdict"] = "на склад WB"
    else:
        out["verdict"] = "свой склад"
    out["why"] = why
    return out


def summary(rows: list[dict]) -> dict:
    move = [r for r in rows if r["verdict"] == "на склад WB"]
    keep = [r for r in rows if r["verdict"] == "свой склад" and r.get("saving_unit") is not None]
    return {"to_wb": len(move), "keep_fbs": len(keep), "no_data": sum(1 for r in rows if r["verdict"] == "нет данных"),
            "saving_month": round(sum(r["saving_month"] or 0 for r in move), 0),
            "no_volume": sum(1 for r in rows if r["verdict"] == "нет данных" and any("габарит" in w for w in r["why"]))}
