"""Заявки на поставку на склады WB: что, сколько и куда везти. Чистая логика, считает код.

Из плана поставок (supply.plan) и сравнения FBS/FBO (fulfillment.compare):
  - в заявку попадают товары, которые надо отгрузить на WB (ship_to_wb > 0) и для которых склад WB не
    проигрывает своему (verdict не «свой склад»);
  - отгрузка товара делится по федеральным округам покупателей (split), мелкие округа («прочие») — в
    главный округ товара;
  - по каждому округу — своя заявка; склад в округе — с самой дешёвой логистикой FBO по тарифам WB
    (коэффициент склада уже в тарифе), ещё два — запасные;
  - заявки меньше MIN_REQUEST штук сливаются в самую крупную: возить пару коробок в отдельный округ невыгодно.

Черновик в WB создаётся только после подтверждения руководителем (main.supply_request_approve). Склад и дату
WB выбирают при планировании поставки в кабинете, поэтому склад здесь — рекомендация для руководителя.
"""
import json
from typing import Optional

from .supply import OTHER

MIN_REQUEST = 10


def _ru(v, d: int = 1) -> str:
    return f"{round(float(v), d):g}".replace(".", ",")


def okrug_key(name: Optional[str]) -> str:
    """«Центральный федеральный округ», «Центральный ФО», «центральный» -> «центральный»."""
    return (name or "").strip().lower().split(" ")[0]


def warehouses_by_okrug(tariffs: list[dict]) -> dict[str, list[dict]]:
    """{округ: склады по возрастанию логистики FBO}. Склады без тарифа FBO пропускаются."""
    out: dict[str, list[dict]] = {}
    for t in tariffs:
        if t.get("delivery_base") is None or not t.get("geo"):
            continue
        out.setdefault(okrug_key(t["geo"]), []).append(
            {"warehouse": t["warehouse"], "delivery_base": t["delivery_base"], "delivery_liter": t.get("delivery_liter"),
             "storage_base": t.get("storage_base")})
    for k in out:
        out[k].sort(key=lambda w: (w["delivery_base"], w.get("storage_base") or 0))
    return out


def propose(plan: dict, fulfillment_rows: list[dict], tariffs: list[dict]) -> list[dict]:
    """Заявки по округам: [{okrug, warehouse, alternatives, items: [{nm_id, article, qty, why}], qty, reason}]."""
    verdict = {r["nm_id"]: r for r in fulfillment_rows}
    whs = warehouses_by_okrug(tariffs)
    by_okrug: dict[str, dict] = {}
    for p in plan.get("products") or []:
        ship = p.get("ship_to_wb") or 0
        f = verdict.get(p["nm_id"]) or {}
        if ship <= 0 or f.get("verdict") == "свой склад":
            continue
        split = [s for s in p.get("split") or [] if s.get("ship")]
        main = next((s["okrug"] for s in split if s["okrug"] != OTHER), None)
        if main is None:
            continue
        parts: dict[str, int] = {}
        for s in split:
            parts[main if s["okrug"] == OTHER else s["okrug"]] = parts.get(main if s["okrug"] == OTHER else s["okrug"], 0) + s["ship"]
        diff = ship - sum(parts.values())  # округление долей — разницу в главный округ
        parts[main] = parts.get(main, 0) + diff
        for okrug, qty in parts.items():
            if qty <= 0:
                continue
            idx = next((s.get("index") for s in split if s["okrug"] == okrug), None)
            why = [f"продаётся {_ru(p.get('per_day') or 0)} шт. в день, на складах WB {p.get('stock_wb') or 0} шт."]
            if idx and idx >= 1.2:
                why.append(f"в этом округе берут в {_ru(idx)} раза чаще, чем товары магазина в среднем")
            if f.get("verdict") == "на склад WB" and f.get("saving_month"):
                why.append(f"склад WB выгоднее своего на {f['saving_month']:.0f} ₽ в месяц")
            r = by_okrug.setdefault(okrug, {"okrug": okrug, "items": []})
            r["items"].append({"nm_id": p["nm_id"], "article": p.get("article"), "qty": qty, "why": "; ".join(why)})
    reqs = sorted(by_okrug.values(), key=lambda r: -sum(i["qty"] for i in r["items"]))
    if len(reqs) > 1:  # мелкие заявки — в самую крупную
        big, kept = reqs[0], [reqs[0]]
        for r in reqs[1:]:
            if sum(i["qty"] for i in r["items"]) < MIN_REQUEST:
                for it in r["items"]:
                    same = next((x for x in big["items"] if x["nm_id"] == it["nm_id"]), None)
                    if same:
                        same["qty"] += it["qty"]
                    else:
                        big["items"].append(it)
            else:
                kept.append(r)
        reqs = kept
    out = []
    for r in reqs:
        cand = whs.get(okrug_key(r["okrug"])) or []
        qty = sum(i["qty"] for i in r["items"])
        wh = cand[0]["warehouse"] if cand else None
        out.append({"okrug": r["okrug"], "warehouse": wh, "alternatives": cand[1:3], "items": r["items"], "qty": qty,
                    "reason": f"{qty} шт. — {r['okrug']}: там покупают эти товары, а со склада в округе доставка быстрее и "
                              "локализация выше" + (f"; склад {wh} — самая дешёвая логистика в округе по тарифам WB"
                                                    if wh else "; тарифов складов округа нет — склад выберите в кабинете")})
    return out


def draft_items(items: list[dict], barcodes: dict[int, list[dict]]) -> tuple[list[dict], list[str], list[str]]:
    """Позиции заявки -> строки черновика WB [{sku, quantity}], товары без штрихкода и предупреждения. У товара с несколькими размерами
    количество делится поровну (остаток — первым размерам): поправьте в черновике в кабинете."""
    out, missing, warnings = [], [], []
    for it in items:
        skus = barcodes.get(it["nm_id"]) or []
        qty = int(it.get("qty") or 0)
        if qty <= 0:
            continue
        if not skus:
            missing.append(f"арт. {it.get('article') or it['nm_id']}: нет штрихкода (нужна категория «Контент» в токене)")
            continue
        n = len(skus)
        for i, s in enumerate(skus):
            q = qty // n + (1 if i < qty % n else 0)
            if q:
                out.append({"sku": s["sku"], "quantity": q})
        if n > 1:
            warnings.append(f"арт. {it.get('article') or it['nm_id']}: {n} размеров, {qty} шт. поделены поровну — "
                            "проверьте в черновике")
    return out, missing, warnings


def parse_barcodes(raw: Optional[str]) -> list[dict]:
    try:
        data = json.loads(raw) if raw else []
    except json.JSONDecodeError:
        return []
    return [d for d in data if isinstance(d, dict) and d.get("sku")]
