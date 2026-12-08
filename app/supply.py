"""План поставок: сколько товара нужно, куда везти и где он лучше продаётся. Чистая логика.

Данные: заказы по регионам покупателей за 30 дней (из /supplier/orders), остатки на складах WB и на
своём складе (FBS, из воронки). С 2026 года WB сводит свои склады в API в один «Склад WB РФ», поэтому
план строится по федеральным округам покупателей: склад для поставки выбирается в этом округе.

  скорость продаж   = заказы за 30 дней / 30 (отменённые не считаются)
  нужно на N дней   = скорость × N
  отгрузить на WB   = нужно на N дней − остаток на складах WB, но не больше, чем есть на своём складе
  не хватает        = нужно на N дней − весь остаток (своё производство или закупка)
  по округам        = отгрузка × доля округа в заказах товара (округа меньше MIN_SHARE — в «прочие»)
  индекс округа     = доля округа в заказах товара / доля округа в заказах магазина: > 1,2 — продаётся
                      там лучше, чем магазин в среднем
"""
import math
from typing import Optional

PERIOD_DAYS = 30
MIN_SHARE = 5.0
OTHER = "Прочие округа"


def plan(regions: list[dict], stocks: dict[int, dict], info: dict[int, dict], cover_days: int = 30,
         period_days: int = PERIOD_DAYS) -> dict:
    """regions — строки RegionDay за период; stocks — {nm: {quantity, wb_quantity, mp_quantity, in_way}};
    info — {nm: {article, abc}}."""
    by_nm: dict[int, dict[str, int]] = {}
    shop: dict[str, int] = {}
    for r in regions:
        by_nm.setdefault(r["nm_id"], {})
        by_nm[r["nm_id"]][r["okrug"]] = by_nm[r["nm_id"]].get(r["okrug"], 0) + r["orders_qty"]
        shop[r["okrug"]] = shop.get(r["okrug"], 0) + r["orders_qty"]
    shop_total = sum(shop.values())
    shop_share = {k: v / shop_total * 100 for k, v in shop.items()} if shop_total else {}

    rows = []
    for nm in set(by_nm) | {nm for nm, s in stocks.items() if s.get("quantity")}:
        okr = by_nm.get(nm, {})
        orders = sum(okr.values())
        st = stocks.get(nm) or {}
        wb, mp = st.get("wb_quantity"), st.get("mp_quantity")
        total = st.get("quantity") or 0
        speed = orders / period_days
        need = math.ceil(speed * cover_days)
        ship = max(0, need - (wb or 0)) if wb is not None else None
        if ship is not None and mp is not None:
            ship = min(ship, mp)
        lack = max(0, need - total)
        shares = sorted(((k, v / orders * 100) for k, v in okr.items()), key=lambda kv: -kv[1]) if orders else []
        split, other = [], 0.0
        for k, share in shares:
            if share >= MIN_SHARE:
                split.append({"okrug": k, "share": round(share, 1),
                              "index": round(share / shop_share[k], 2) if shop_share.get(k) else None,
                              "ship": round((ship or 0) * share / 100)})
            else:
                other += share
        if other:
            split.append({"okrug": OTHER, "share": round(other, 1), "index": None,
                          "ship": round((ship or 0) * other / 100)})
        rows.append({
            "nm_id": nm, "article": (info.get(nm) or {}).get("article"), "abc": (info.get(nm) or {}).get("abc"),
            "orders_30": orders, "per_day": round(speed, 2), "stock": total, "stock_wb": wb, "stock_mp": mp,
            "in_way": st.get("in_way"),
            "days_left": round(total / speed, 1) if speed else None,
            "days_left_wb": round((wb or 0) / speed, 1) if speed and wb is not None else None,
            "need": need, "ship_to_wb": ship, "lack": lack,
            "best_okrugs": [s for s in split if s["okrug"] != OTHER and (s["index"] or 0) >= 1.2][:3],
            "split": split,
        })
    rows.sort(key=lambda r: (-(r["orders_30"]), r["nm_id"]))
    return {"cover_days": cover_days, "period_days": period_days,
            "shop_okrugs": [{"okrug": k, "share": round(v, 1)} for k, v in sorted(shop_share.items(), key=lambda kv: -kv[1])],
            "products": rows,
            "totals": {"lack": sum(r["lack"] for r in rows), "ship_to_wb": sum(r["ship_to_wb"] or 0 for r in rows),
                       "urgent": sum(1 for r in rows if r["days_left"] is not None and r["days_left"] < 7)}}


def urgency(r: dict) -> Optional[str]:
    if r["days_left"] is None:
        return None
    return "срочно" if r["days_left"] < 7 else "скоро" if r["days_left"] < 14 else None
