"""Изменения WB: разбор новостей, уведомлений, тарифов, комиссий и замеров в события ленты. Чистая логика.

Ответы WB (спецификация 12.2026):
- новости: {id, header, content, date, types: [{id, name}]};
- уведомления: {id (uuid), title, text, date, linkData: {linkHref, linkText}};
- тарифы коробов: warehouseList[{warehouseName, geoName, boxDeliveryBase, boxDeliveryLiter, boxDeliveryCoefExpr,
  boxDeliveryMarketplaceBase/Liter/CoefExpr, boxStorageBase/Liter/CoefExpr}] — числа строками «11,2» или «-»;
- комиссии: report[{subjectID, subjectName, parentName, kgvpMarketplace, paidStorageKgvp, kgvpSupplier, ...}];
- замеры: reports[{nmId, dimId, volume, width, length, height, dt}], штрафы — плюс volumeSup, prcOver,
  penaltyAmount, reversalAmount, isValid, dtBonus, dateStart, dateEnd.
"""
import re
from typing import Any, Optional

TOPICS = ("логистика", "хранение", "комиссия", "тарифы", "штрафы", "замеры", "реклама", "цены и акции",
          "поставки", "отзывы", "финансы", "правила", "API", "заказы", "прочее")
IMPORTANCE = {0: "шум", 1: "к сведению", 2: "важно", 3: "срочно"}
KIND_NAMES = {"news": "Новость WB", "notice": "Уведомление", "tariff": "Тарифы", "commission": "Комиссия",
              "measure": "Замер", "penalty": "Штраф за габариты"}

# уведомления, которые не несут изменений: новые заказы и т. п. — без ИИ, в шум
NOISE = re.compile(r"нов(ый|ые|ых) заказ|у вас \d* ?заказ|сборочн(ое|ые) задани", re.I)


def num(v: Any) -> Optional[float]:
    """«11,2» -> 11.2; «-», пусто -> None."""
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).replace(" ", "").replace(" ", "").replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return None


def news_event(n: dict) -> dict:
    tags = ", ".join(t.get("name", "") for t in n.get("types") or [] if t.get("name"))
    return {"kind": "news", "ext_id": str(n.get("id")), "date": str(n.get("date") or "")[:25],
            "title": (n.get("header") or "").strip(), "text": (n.get("content") or "").strip(), "tags": tags or None,
            "link": f"https://seller.wildberries.ru/news-v2/events/{n.get('id')}" if n.get("id") else None}


def notice_event(n: dict) -> dict:
    link = (n.get("linkData") or {}).get("linkHref")
    ev = {"kind": "notice", "ext_id": str(n.get("id")), "date": str(n.get("date") or "")[:25],
          "title": (n.get("title") or "").strip(), "text": (n.get("text") or "").strip(), "link": link}
    if NOISE.search(ev["title"] + " " + ev["text"][:200]):
        ev.update(topic="заказы", importance=0, relevant=True, analyzed=True)
    return ev


# ---- тарифы ----

TARIFF_FIELDS = {  # наше поле -> поле WB
    "delivery_base": "boxDeliveryBase", "delivery_liter": "boxDeliveryLiter", "delivery_coef": "boxDeliveryCoefExpr",
    "fbs_base": "boxDeliveryMarketplaceBase", "fbs_liter": "boxDeliveryMarketplaceLiter",
    "fbs_coef": "boxDeliveryMarketplaceCoefExpr",
    "storage_base": "boxStorageBase", "storage_liter": "boxStorageLiter", "storage_coef": "boxStorageCoefExpr",
}
TARIFF_LABELS = {"delivery_coef": "коэф. логистики FBO", "fbs_coef": "коэф. логистики FBS",
                 "storage_coef": "коэф. хранения", "delivery_base": "логистика FBO, 1 л",
                 "fbs_base": "логистика FBS, 1 л", "storage_base": "хранение, 1 л"}


def tariff_rows(data: dict) -> list[dict]:
    out = []
    for w in (data or {}).get("warehouseList") or []:
        name = (w.get("warehouseName") or "").strip()
        if name:
            out.append({"warehouse": name, "geo": w.get("geoName"),
                        **{k: num(w.get(src)) for k, src in TARIFF_FIELDS.items()}})
    return out


def tariff_changes(old: list[dict], new: list[dict]) -> list[dict]:
    """Изменения тарифов по складам: [{warehouse, field, old, new, pct}], сначала самые большие."""
    before = {r["warehouse"]: r for r in old}
    out = []
    for r in new:
        o = before.get(r["warehouse"])
        if not o:
            continue
        for f in TARIFF_LABELS:
            a, b = o.get(f), r.get(f)
            if a is not None and b is not None and abs(a - b) > 1e-9:
                out.append({"warehouse": r["warehouse"], "field": f, "old": a, "new": b,
                            "pct": round((b - a) / a * 100, 1) if a else None})
    return sorted(out, key=lambda c: -abs(c["pct"] or 0))


def tariff_event(changes: list[dict], day: str, future: bool, max_lines: int = 15) -> Optional[dict]:
    if not changes:
        return None
    up = sum(1 for c in changes if c["new"] > c["old"])
    whs = len({c["warehouse"] for c in changes})
    lines = [f"{c['warehouse']}: {TARIFF_LABELS[c['field']]} {c['old']:g} → {c['new']:g}"
             + (f" ({c['pct']:+.0f} %)" if c["pct"] is not None else "") for c in changes[:max_lines]]
    if len(changes) > max_lines:
        lines.append(f"…и ещё изменений: {len(changes) - max_lines}")
    when = f"с {day[8:10]}.{day[5:7]}.{day[:4]}"
    title = (f"Тарифы WB изменятся {when}" if future else f"Тарифы WB изменились {when}") + f": складов {whs}"
    fbs = [c for c in changes if c["field"] == "fbs_coef"]
    facts = (f"{'Объявлены новые' if future else 'Изменились'} тарифы на {whs} складах {when}: выросло {up}, "
             f"снизилось {len(changes) - up} показателей."
             + (f" Логистика FBS (основная для магазина): {len(fbs)} изменений, крупнейшее — {fbs[0]['warehouse']} "
                f"{fbs[0]['old']:g} → {fbs[0]['new']:g} %." if fbs else ""))
    rising = any((c["pct"] or 0) >= 10 for c in changes if c["field"] in ("fbs_coef", "delivery_coef", "storage_coef"))
    return {"kind": "tariff", "ext_id": ("next-" if future else "chg-") + day, "date": day + "T00:00:00+03:00",
            "title": title, "text": "\n".join(lines), "topic": "тарифы", "importance": 2 if rising or fbs else 1,
            "relevant": True, "facts": facts, "analyzed": True}


# ---- комиссии ----

COMM_FIELDS = {"fbs": "kgvpMarketplace", "fbw": "paidStorageKgvp", "dbs": "kgvpSupplier",
               "edbs": "kgvpSupplierExpress", "pickup": "kgvpPickup", "booking": "kgvpBooking"}
COMM_LABELS = {"fbs": "FBS", "fbw": "FBW (склад WB)", "dbs": "DBS"}


def commission_rows(report: list[dict]) -> list[dict]:
    return [{"subject_id": int(r["subjectID"]), "subject": r.get("subjectName") or "", "parent": r.get("parentName"),
             **{k: num(r.get(src)) for k, src in COMM_FIELDS.items()}}
            for r in report or [] if r.get("subjectID") is not None]


def commission_events(old: dict[int, dict], new: list[dict], ours: set[str], day: str) -> list[dict]:
    """События об изменении комиссии — только по предметам, которые магазин продаёт (ours — названия)."""
    out = []
    for r in new:
        o = old.get(r["subject_id"])
        if not o or r["subject"] not in ours:
            continue
        diffs = [(k, o.get(k), r.get(k)) for k in COMM_LABELS
                 if o.get(k) is not None and r.get(k) is not None and abs(o[k] - r[k]) > 1e-9]
        if not diffs:
            continue
        text = "; ".join(f"{COMM_LABELS[k]} {a:g} → {b:g} %" for k, a, b in diffs)
        out.append({"kind": "commission", "ext_id": f"{r['subject_id']}-{day}", "date": day + "T00:00:00+03:00",
                    "title": f"Комиссия WB по категории «{r['subject']}» изменилась", "text": text,
                    "topic": "комиссия", "importance": 2 if any(b > a for _, a, b in diffs) else 1, "relevant": True,
                    "facts": f"С {day[8:10]}.{day[5:7]} комиссия по «{r['subject']}»: {text}.", "analyzed": True})
    return out


# ---- замеры ----

def _dims(r: dict, suffix: str = "") -> Optional[str]:
    vals = [r.get(f"length{suffix}"), r.get(f"width{suffix}"), r.get(f"height{suffix}")]
    return "×".join(str(v) for v in vals) if all(v is not None for v in vals) else None


def measurement_row(r: dict, kind: str) -> dict:
    return {"kind": kind, "dim_id": int(r.get("dimId") or 0), "nm_id": int(r.get("nmId") or 0),
            "subject": r.get("subjectName") or None, "dt": str(r.get("dtBonus") or r.get("dt") or "")[:25],
            "volume": num(r.get("volume")), "dims": _dims(r), "volume_card": num(r.get("volumeSup")),
            "dims_card": _dims(r, "Sup"), "prc_over": num(r.get("prcOver")), "penalty": num(r.get("penaltyAmount")),
            "reversal": num(r.get("reversalAmount")), "is_valid": r.get("isValid"),
            "coef_from": (str(r["dateStart"])[:25] if r.get("dateStart") else None),
            "coef_to": (str(r["dateEnd"])[:25] if r.get("dateEnd") else None),
            "photo": (r.get("photoUrls") or [None])[0]}


def measurement_event(m: dict, article: Optional[str] = None) -> dict:
    name = f"арт. {m['nm_id']}" + (f" ({article})" if article else "")
    if m["kind"] == "penalty":
        status = "" if m.get("is_valid") is None else (" Замер подтверждён." if m["is_valid"] else " Замер отменён.")
        facts = (f"Склад WB намерил у {name} {m['volume']:g} л ({m['dims']} см), в карточке {m['volume_card']:g} л "
                 f"({m['dims_card']} см) — больше на {m['prc_over']:g} %. Штраф {m['penalty'] or 0:g} ₽"
                 + (f", сторно {m['reversal']:g} ₽" if m.get("reversal") else "")
                 + (f". Повышенный коэффициент логистики с {m['coef_from'][:10]} по {(m['coef_to'] or '')[:10]}"
                    if m.get("coef_from") else "") + f".{status} Проверьте габариты в карточке.")
        return {"kind": "penalty", "ext_id": str(m["dim_id"]), "date": m["dt"], "nm_id": m["nm_id"],
                "title": f"Штраф за занижение габаритов: {name}", "text": facts, "topic": "замеры",
                "importance": 3 if m.get("is_valid") is not False else 1, "relevant": True, "facts": facts,
                "analyzed": True}
    facts = f"Склад WB замерил {name}: {m['volume']:g} л, {m['dims']} см." if m.get("volume") is not None else \
        f"Склад WB замерил {name}."
    return {"kind": "measure", "ext_id": str(m["dim_id"]), "date": m["dt"], "nm_id": m["nm_id"],
            "title": f"Замер габаритов: {name}", "text": facts, "topic": "замеры", "importance": 1, "relevant": True,
            "facts": facts + " Если объём больше, чем в карточке, будет штраф и дороже логистика.", "analyzed": True}


def memory(events: list[dict], limit: int = 40) -> list[dict]:
    """Что передать ИИ-менеджеру: значимые и касающиеся магазина изменения, новые сверху."""
    keep = [e for e in events if e.get("analyzed") and e.get("relevant") is not False and (e.get("importance") or 0) >= 1
            and e.get("topic") != "заказы"]
    keep.sort(key=lambda e: e.get("date") or "", reverse=True)
    top = [e for e in keep if (e.get("importance") or 0) >= 2][:limit]
    rest = [e for e in keep if (e.get("importance") or 0) < 2][:max(0, limit - len(top))]
    return [{"date": (e.get("date") or "")[:10], "source": KIND_NAMES.get(e["kind"], e["kind"]), "topic": e.get("topic"),
             "importance": IMPORTANCE.get(e.get("importance") or 0), "title": e.get("title"),
             "facts": e.get("facts") or (e.get("text") or "")[:300], **({"nm_id": e["nm_id"]} if e.get("nm_id") else {})}
            for e in sorted(top + rest, key=lambda e: e.get("date") or "", reverse=True)]
