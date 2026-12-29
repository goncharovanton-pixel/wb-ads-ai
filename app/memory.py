"""Долгая память ИИ-менеджера — в базе, а не в модели.

Модель ничего не помнит между запросами и при смене провайдера (Claude → GPT → DeepSeek) не переносит опыт.
Поэтому опыт хранится здесь: записи памяти (MemoryNote — факты, решения владельца, правила, выводы) и журнал
работы (AiLog — вопросы, ответы, советы). При каждом запросе модель получает память и последние дела
(context), а после разговора вынесенные из него новые факты и решения сохраняются (extract).
Всё выгружается в файл JSON или Markdown (export) и загружается обратно (import_notes) — для переноса.
"""
import json
from typing import Optional

from . import llm

KINDS = {"fact": "факт о магазине", "decision": "решение владельца", "rule": "правило работы", "lesson": "вывод из опыта"}
SOURCES = {"owner": "владелец", "ai": "ИИ-менеджер", "import": "перенесено"}
KIND_LABELS = {"chat": "вопрос менеджеру", "drr": "совет по ДРР", "supply": "совет по поставкам",
               "pricing": "совет по ценам", "ads": "разбор рекламы", "brief": "советы на сводке",
               "factors": "выводы о факторах продаж"}
MAX_NOTES, MAX_LOG = 80, 12


def context(notes: list[dict], logs: list[dict]) -> dict:
    """Что передать модели: закреплённые и новые записи памяти, затем последние дела менеджера."""
    ordered = sorted(notes, key=lambda n: (not n.get("pinned"), -(n.get("id") or 0)))[:MAX_NOTES]
    return {
        "notes": [{"kind": KINDS.get(n["kind"], n["kind"]), "text": n["text"],
                   "date": str(n.get("created_at") or "")[:10], "from": SOURCES.get(n.get("source"), n.get("source")),
                   **({"nm_id": n["nm_id"]} if n.get("nm_id") else {}), **({"pinned": True} if n.get("pinned") else {})}
                  for n in ordered],
        "recent_work": [{"date": str(l.get("created_at") or "")[:16], "what": KIND_LABELS.get(l["kind"], l["kind"]),
                         "question": (l.get("question") or "")[:300], "answer": _short(l.get("answer") or "", 500)}
                        for l in logs[:MAX_LOG]],
    }


def _short(text: str, n: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= n else text[:n].rsplit(" ", 1)[0] + "…"


PROMPT_RULES = (
    "memory — долгая память, общая для всех моделей, которые работали с этим магазином: notes — факты о "
    "магазине, решения и договорённости владельца, правила работы и выводы из опыта (pinned — главные); "
    "recent_work — что менеджер делал недавно: вопросы и краткие ответы. Решения и правила владельца "
    "выполняй, не спорь с ними молча: если свежие цифры им противоречат, прямо скажи об этом. Не повторяй "
    "советы, которые уже давал, если ничего не изменилось, — сошлись на них и скажи, что нового."
)

EXTRACT_SYSTEM = (
    "Ты ведёшь долгую память ИИ-менеджера магазина на Wildberries. Тебе дают уже сохранённые записи памяти и "
    "новый разговор или совет. Вынеси только то, что стоит помнить месяцами и что пригодится любой модели, "
    "которая продолжит работу: решения и договорённости владельца («XWAY отключаем», «на кружки ДРР не выше 12 %»), "
    "правила работы («цены не снижать ниже 990 ₽»), устойчивые факты о магазине («80 % заказов со своего склада», "
    "«производство в Иваново, срок 3 недели»), выводы из опыта («реклама в рекомендациях у шапок не окупается»). "
    "Не записывай: цифры, которые меняются каждый день (остатки, заказы за неделю), сами вопросы, общие советы, "
    "то, что уже есть в памяти. Каждая запись — одно самостоятельное предложение, понятное без разговора, с "
    "артикулом WB, если речь о товаре. Ответ — только JSON-массив: "
    "[{\"kind\": \"fact|decision|rule|lesson\", \"text\": \"...\", \"nm_id\": число или null}]; нечего записать — []."
)


async def extract(existing: list[str], kind: str, question: str, answer: str, model: str = "") -> list[dict]:
    payload = json.dumps({"memory": existing[-150:], "new": {"what": KIND_LABELS.get(kind, kind),
                          "question": question[:3000], "answer": answer[:6000]}}, ensure_ascii=False)
    raw = await llm.chat(EXTRACT_SYSTEM, [{"role": "user", "content": payload}], max_tokens=800, model=model)
    return parse_notes(raw, existing)


def parse_notes(raw: str, existing: list[str]) -> list[dict]:
    start, end = raw.find("["), raw.rfind("]")
    if start < 0 or end <= start:
        return []
    try:
        items = json.loads(raw[start:end + 1])
    except json.JSONDecodeError:
        return []
    seen = {_key(t) for t in existing}
    out = []
    for it in items if isinstance(items, list) else []:
        text = str((it or {}).get("text") or "").strip() if isinstance(it, dict) else ""
        if len(text) < 8 or _key(text) in seen:
            continue
        seen.add(_key(text))
        nm = it.get("nm_id")
        out.append({"kind": it.get("kind") if it.get("kind") in KINDS else "fact", "text": text[:1000],
                    "nm_id": int(nm) if isinstance(nm, (int, float)) or (isinstance(nm, str) and nm.isdigit()) else None})
    return out[:8]


def _key(text: str) -> str:
    return " ".join(str(text).lower().split()).strip(" .")


# ---- перенос ----

FORMAT = "wb-ads-ai-memory/1"


def export_json(shop: str, notes: list[dict], logs: list[dict], changes: list[dict]) -> dict:
    return {"format": FORMAT, "shop": shop,
            "notes": [{k: n.get(k) for k in ("kind", "text", "nm_id", "source", "pinned")} |
                      {"created_at": str(n.get("created_at") or ""), "from_talk": n.get("log_id") is not None} for n in notes],
            "ai_log": [{k: l.get(k) for k in ("kind", "user", "question", "answer", "model")} |
                       {"created_at": str(l.get("created_at") or "")} for l in logs],
            "wb_changes": changes}


def export_markdown(shop: str, notes: list[dict], logs: list[dict], changes: list[dict]) -> str:
    """Досье для любой модели: можно вставить в начало разговора как есть."""
    lines = [f"# Память ИИ-менеджера магазина «{shop}» на Wildberries", "",
             "Это накопленный опыт работы с магазином. Решения и правила владельца — обязательны.", ""]
    for kind, title in (("decision", "Решения владельца"), ("rule", "Правила работы"),
                        ("fact", "Факты о магазине"), ("lesson", "Выводы из опыта")):
        part = [n for n in notes if n["kind"] == kind]
        if part:
            lines += [f"## {title}", ""] + [f"- {'📌 ' if n.get('pinned') else ''}{n['text']}"
                                             + (f" (арт. {n['nm_id']})" if n.get("nm_id") else "")
                                             + f" — {str(n.get('created_at') or '')[:10]}" for n in part] + [""]
    if changes:
        lines += ["## Важные изменения WB", ""] + [f"- {c['date']}: {c['title']} — {c.get('facts') or ''}" for c in changes] + [""]
    if logs:
        lines += ["## Последние вопросы и советы", ""]
        for l in logs[:40]:
            lines += [f"### {str(l.get('created_at') or '')[:16]} · {KIND_LABELS.get(l['kind'], l['kind'])}"
                      + (f" · {l['model']}" if l.get("model") else ""), "",
                      f"**Вопрос:** {_short(l.get('question') or '', 600)}", "", _short(l.get("answer") or "", 1500), ""]
    return "\n".join(lines)


def import_notes(data: dict, existing: list[str]) -> list[dict]:
    """Записи из файла памяти (export_json) без повторов. Журнал не импортируется — это история."""
    if not isinstance(data, dict) or data.get("format") != FORMAT:
        raise ValueError("Это не файл памяти WB Ads AI")
    seen, out = {_key(t) for t in existing}, []
    for n in data.get("notes") or []:
        text = str(n.get("text") or "").strip()
        if not text or _key(text) in seen:
            continue
        seen.add(_key(text))
        out.append({"kind": n.get("kind") if n.get("kind") in KINDS else "fact", "text": text[:1000],
                    "nm_id": n.get("nm_id") if isinstance(n.get("nm_id"), int) else None,
                    "pinned": bool(n.get("pinned")), "source": "import",
                    # запись из разговора остаётся скрытой от менеджера: номер 0 не совпадает ни с одним его разговором
                    **({"log_id": 0} if n.get("from_talk") or n.get("source") == "ai" else {})})
    return out


def model_name(model: Optional[str] = None) -> str:
    from .config import settings
    return f"{model or settings.llm_model} ({llm.provider()})"


def parse_lessons(raw: str, existing: list[str]) -> tuple[str, list[dict]]:
    """Ответ advisor.learn_factors -> (текст для владельца, новые выводы). У вывода replaces — какой старый заменить."""
    start, end = raw.find("{"), raw.rfind("}")
    try:
        data = json.loads(raw[start:end + 1]) if 0 <= start < end else {}
    except json.JSONDecodeError:
        data = {}
    if not isinstance(data, dict) or not data:
        return raw.strip(), []
    items = data.get("lessons") if isinstance(data.get("lessons"), list) else []
    replaced = {_key(str(it.get("replaces"))) for it in items if isinstance(it, dict) and it.get("replaces")}
    notes = parse_notes(json.dumps([{**it, "kind": "lesson"} for it in items if isinstance(it, dict)], ensure_ascii=False),
                        [t for t in existing if _key(t) not in replaced])
    by_text = {_key(str(it.get("text") or "")): it for it in items if isinstance(it, dict)}
    for n in notes:
        n["kind"] = "lesson"
        rep = (by_text.get(_key(n["text"])) or {}).get("replaces")
        n["replaces"] = str(rep).strip() if rep else None
    return str(data.get("summary") or "").strip(), notes[:6]
