"""Единая финальная проверка ставки перед отправкой в WB. Чистая логика без сети и БД.

Через неё проходят все пути: ручное «Применить», автопилот, повтор и откат. Любой отказ означает
«в WB ничего не уходит» и точную причину для владельца. Ставки в рублях: CPM за 1000 показов, CPC за клик.
"""
import math
from dataclasses import dataclass
from typing import Optional

MAX_ADVICE_AGE_MIN = 30.0  # совет старше — считаем устаревшим: пересчитать, но не применять


@dataclass
class Verdict:
    ok: bool
    code: str            # ok / noop / halted / dry_run / not_allowed / repeat / stale / old / unit / step /
                         # unknown_min / min_over_cap / over_cap / under_min
    reason: str          # точная причина по-русски
    diff: Optional[float] = None  # реальная разница новой и текущей ставки, ₽ (None — не посчитана)


def _rub(x: float, payment_type: str) -> str:
    return f"{x:.2f}" if payment_type == "cpc" else f"{x:g}"


def check_bid(*, payment_type: str, current_bid: Optional[float], advice_old_bid: Optional[float],
              new_bid, min_bid: Optional[float], max_cpm: float, max_cpc: float,
              halted: bool = False, dry_run: bool = False, allowed: bool = True,
              status: Optional[str] = "proposed", advice_age_min: float = 0.0) -> Verdict:
    """Можно ли отправить new_bid. current_bid — ставка в WB по последним данным, advice_old_bid — та,
    от которой считался совет. min_bid None/≤0 — минимум неизвестен: не подставляем 0 и ничего не шлём."""
    if status not in (None, "proposed"):
        return Verdict(False, "repeat", f"Решение уже обработано (статус «{status}») — повторно не отправляем")
    if dry_run:
        return Verdict(False, "dry_run", "Включён DRY_RUN: ставки в WB не отправляются")
    if halted:
        return Verdict(False, "halted", "Включён стоп-кран: в WB ничего не отправляется")
    if not allowed:
        return Verdict(False, "not_allowed", "Нет полномочий: у товара выключен ИИ или владелец не отдал управление рекламой")
    if payment_type not in ("cpm", "cpc"):
        return Verdict(False, "unit", f"Неизвестный тип оплаты «{payment_type}» (нужен cpm или cpc) — единицы ставки не определить")
    if isinstance(new_bid, bool) or not isinstance(new_bid, (int, float)) or not math.isfinite(new_bid) or new_bid <= 0:
        return Verdict(False, "unit", f"Некорректная ставка {new_bid!r}: нужно положительное число в рублях")
    if current_bid is None or not math.isfinite(current_bid):
        return Verdict(False, "stale", "Текущая ставка в WB неизвестна — сначала обновите данные")
    if advice_old_bid is None or abs(current_bid - advice_old_bid) >= 0.005:
        return Verdict(False, "stale", f"Ставка в WB уже {_rub(current_bid, payment_type)} ₽, а совет считался от "
                       f"{'неизвестной' if advice_old_bid is None else _rub(advice_old_bid, payment_type)} ₽: "
                       f"совет устарел — пересчитайте без применения")
    if advice_age_min > MAX_ADVICE_AGE_MIN:
        return Verdict(False, "old", f"Совету {advice_age_min:.0f} мин (допустимо {MAX_ADVICE_AGE_MIN:g}) — "
                       f"пересчитайте без применения")
    step_ok = abs(new_bid * 100 - round(new_bid * 100)) < 1e-6 if payment_type == "cpc" else abs(new_bid - round(new_bid)) < 1e-9
    if not step_ok:
        return Verdict(False, "step", f"Ставка {new_bid:g} ₽ не по шагу WB: "
                       f"{'CPC — до копеек' if payment_type == 'cpc' else 'CPM — целые рубли'}")
    cap = max_cpc if payment_type == "cpc" else max_cpm
    if min_bid is None or not math.isfinite(min_bid) or min_bid <= 0:
        return Verdict(False, "unknown_min", "Минимальная ставка WB неизвестна — ставку не отправляем "
                       "(неизвестный минимум не считается нулём). Обновите данные")
    if min_bid > cap:
        return Verdict(False, "min_over_cap", f"Минимальная ставка WB {min_bid:g} ₽ выше вашего потолка {cap:g} ₽ "
                       f"(текущая {_rub(current_bid, payment_type)} ₽) — ставку не меняем: поднимите потолок или остановите кампанию")
    if new_bid > cap:
        return Verdict(False, "over_cap", f"Ставка {_rub(new_bid, payment_type)} ₽ выше вашего потолка {cap:g} ₽")
    if new_bid < min_bid:
        return Verdict(False, "under_min", f"Ставка {_rub(new_bid, payment_type)} ₽ ниже минимальной WB {min_bid:g} ₽")
    diff = round(new_bid - current_bid, 2)
    if abs(diff) < 0.005:
        return Verdict(False, "noop", f"Ставка уже {_rub(current_bid, payment_type)} ₽ — менять нечего", 0.0)
    return Verdict(True, "ok", f"{_rub(current_bid, payment_type)} → {_rub(new_bid, payment_type)} ₽ ({diff:+g} ₽)", diff)
