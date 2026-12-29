"""Раскладка этикеток и PDF. Правило одно: всё помещается целиком или строка получает ошибку —
ничего не обрезается и не накладывается. Предпросмотр строится из этого же PDF."""
import io
import math
from pathlib import Path

from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas

from . import barcodes, symbols
from .schema import MAX_LABELS, Item, Settings

FONTS = {"sans": ("WBSans", "WBSans-Bold"), "serif": ("WBSerif", "WBSerif-Bold")}
for _name, _file in (("WBSans", "DejaVuSans"), ("WBSans-Bold", "DejaVuSans-Bold"),
                     ("WBSerif", "DejaVuSerif"), ("WBSerif-Bold", "DejaVuSerif-Bold")):
    pdfmetrics.registerFont(TTFont(_name, str(Path(__file__).parent / "fonts" / f"{_file}.ttf")))

A4 = (210.0, 297.0)
DOT = 25.4 / 203  # точка термопринтера 203 dpi
MIN_MODULE = 2 * DOT  # уже двух точек штрих читается ненадёжно
MIN_BAR = 8.0
TRIM = 0.008  # мм с каждой стороны штриха
MIN_FONT = 5.0
PT = 25.4 / 72  # пункт в мм
PICT = 6.0  # знак, мм
FIELD_NAMES = {"name": "название", "vendor_code": "артикул продавца", "mp_code": "артикул маркетплейса", "color": "цвет",
               "size": "размер", "brand": "бренд", "country": "страна", "composition": "состав", "made_on": "изготовлено",
               "best_before": "годен до", "certificate": "сертификат", "extra": "свободные поля",
               "box_number": "номер короба", "quantity": "количество", "seller": "продавец"}
EPS = 1e-6


class LayoutError(Exception):
    def __init__(self, rows: list):
        super().__init__("; ".join(f"строка {r['row'] + 1}: {', '.join(r['errors'])}" for r in rows if r["row"] >= 0))
        self.rows = rows


def label_size(s: Settings) -> tuple:
    if s.mode == "thermal" and s.orientation == "landscape":
        return s.height, s.width
    return s.width, s.height


def page_grid(s: Settings) -> tuple:
    """(ширина листа, высота листа, столбцов, строк)."""
    w, h = label_size(s)
    if s.mode == "thermal":
        if w > A4[0] + EPS or h > A4[1] + EPS:
            raise LayoutError([{"row": -1, "errors": ["Этикетка не больше 210×297 мм"]}])
        return w, h, 1, 1
    pw, ph = A4 if s.orientation == "portrait" else A4[::-1]
    m = s.page_margins
    cols = int((pw - m.left - m.right + s.gap_x + EPS) // (w + s.gap_x))
    rows = int((ph - m.top - m.bottom + s.gap_y + EPS) // (h + s.gap_y))
    if cols < 1 or rows < 1:
        raise LayoutError([{"row": -1, "errors": [f"Этикетка {w:g}×{h:g} мм не помещается на лист A4 с такими полями"]}])
    return pw, ph, cols, rows


def texts(item: Item, s: Settings, part: str) -> list:
    """Строки этикетки: (текст, жирный). part: all | code (короткая) | info (без штрихкода)."""
    out = []

    def add(label, value, bold=False):
        value = " ".join(value.split())
        if value:
            out.append((f"{label}: {value}" if label else value, bold))

    add("", item.name, True)
    if item.kind == "box":
        add("Короб/паллета №", item.box_number)
        add("Количество", item.quantity)
    add("Артикул продавца", item.vendor_code)
    add("Артикул маркетплейса", item.mp_code)
    if s.merge_color_size and item.color and item.size:
        add("Цвет/размер", f"{item.color} / {item.size}")
    else:
        add("Цвет", item.color)
        add("Размер", item.size)
    if part != "code":
        add("Бренд", item.brand)
        add("Страна", item.country)
        add("Состав", item.composition)
        add("Изготовлено", item.made_on)
        add("Годен до", item.best_before)
        add("Сертификат", item.certificate)
        for line in item.extra.splitlines():
            add("", line)
        add(s.seller_role, s.seller)
    return out


def wrap(text: str, font: str, size: float, width: float) -> list:
    """Перенос по словам; слово длиннее строки переносится по буквам."""
    lines, cur = [], ""
    for word in text.split():
        probe = f"{cur} {word}" if cur else word
        if pdfmetrics.stringWidth(probe, font, size) <= width:
            cur = probe
            continue
        if cur:
            lines.append(cur)
        cur = word
        while pdfmetrics.stringWidth(cur, font, size) > width and len(cur) > 1:
            n = len(cur) - 1
            while n > 1 and pdfmetrics.stringWidth(cur[:n], font, size) > width:
                n -= 1
            lines.append(cur[:n])
            cur = cur[n:]
    return lines + ([cur] if cur else [])


def missing_glyphs(values: list, font: str) -> str:
    cmap = pdfmetrics.getFont(font).face.charToGlyph
    return "".join(sorted({c for v in values for c in v if not c.isspace() and ord(c) not in cmap}))


def block_name(e, n: int) -> str:
    what = {"field": FIELD_NAMES.get(e.field, e.field), "text": "свой текст", "barcode": "штрихкод", "marks": "знаки"}[e.type]
    return f"блок {n + 1} ({what})"


def check_design(s: Settings) -> list:
    """Ошибки самого шаблона: выход за этикетку и наложение блоков."""
    w, h = label_size(s)
    els = s.design.elements
    errors = [f"Свой дизайн: {block_name(e, n)} выходит за этикетку {w:g}×{h:g} мм"
              for n, e in enumerate(els) if e.x + e.w > w + EPS or e.y + e.h > h + EPS]
    for n, a in enumerate(els):
        for k in range(n + 1, len(els)):
            b = els[k]
            if a.x < b.x + b.w - EPS and b.x < a.x + a.w - EPS and a.y < b.y + b.h - EPS and b.y < a.y + a.h - EPS:
                errors.append(f"Свой дизайн: {block_name(a, n)} и {block_name(b, k)} накладываются друг на друга")
    if s.split:
        errors.append("Свой дизайн не сочетается с «Код и сведения — разными этикетками»: снимите эту отметку")
    return errors


def _value(item: Item, s: Settings, e) -> list:
    """Строки блока до переноса: то, что ввёл пользователь, без выдуманных значений."""
    if e.type == "text":
        raw = e.text
    else:
        raw = s.seller if e.field == "seller" else getattr(item, e.field)
    lines = [" ".join(x.split()) for x in raw.splitlines()]
    lines = [x for x in lines if x]
    if lines and e.caption.strip():
        lines[0] = f"{' '.join(e.caption.split())} {lines[0]}"
    return lines


def plan_design(item: Item, s: Settings) -> tuple:
    """То же правило, что в стандартной раскладке: всё помещается в свой блок целиком или ошибка."""
    regular, strong = FONTS[s.font]
    errors, blocks, code, marks_at = [], [], None, None
    marks = [p for p in item.pictograms if p in symbols.PICTOGRAMS]
    if len(marks) != len(item.pictograms):
        errors.append("Неизвестный знак")
    needs_code = item.kind != "care"
    for n, e in enumerate(s.design.elements):
        name = block_name(e, n)
        if e.type == "barcode":
            if not needs_code:
                continue
            error = barcodes.validate(item.symbology, item.code)
            if error:
                errors.append(error)
                continue
            _, modules = barcodes.bars(item.symbology, item.code)
            total = modules + sum(barcodes.QUIET[item.symbology])
            module = min(s.module, e.w / total)
            if s.mode == "thermal":
                module = math.floor(module / DOT + EPS) * DOT
            if module < MIN_MODULE - EPS:
                errors.append(f"Свой дизайн: {name} — узко, нужно не меньше {total * MIN_MODULE:.1f} мм")
                continue
            digits = min(8.0, max(6.0, e.font_size))
            dw = pdfmetrics.stringWidth(item.code, regular, digits)
            if dw > e.w * mm:
                digits = digits * e.w * mm / dw
            digits_h = digits * 1.2 * PT
            if digits < MIN_FONT or e.h - digits_h < MIN_BAR - EPS:
                errors.append(f"Свой дизайн: {name} — мало места для штрихов и подписи, нужно не меньше "
                              f"{MIN_BAR + max(digits, MIN_FONT) * 1.2 * PT:.1f} мм по высоте")
                continue
            code = {"module": module, "total": total, "digits": digits, "digits_h": digits_h,
                    "bar": e.h - digits_h, "at": e}
        elif e.type == "marks":
            names = marks + (["EAC"] if item.eac else [])
            per_row = max(1, int((e.w + 1) // (PICT + 1)))
            if names and (e.w < PICT - EPS or math.ceil(len(names) / per_row) * (PICT + 1) - 1 > e.h + EPS):
                errors.append(f"Свой дизайн: {name} — знаки не помещаются, увеличьте блок")
            marks_at = (e, names, per_row)
        else:
            source = _value(item, s, e)
            if not source:
                continue
            font = strong if e.bold else regular
            bad = missing_glyphs(source, font)
            if bad:
                errors.append(f"В шрифте нет символов: {bad[:20]}")
                continue
            size = e.font_size
            while True:
                lines = [x for t in source for x in wrap(t, font, size, e.w * mm)]
                fits = len(lines) * size * s.line_spacing * PT <= e.h + EPS \
                    and all(pdfmetrics.stringWidth(x, font, size) <= e.w * mm + EPS for x in lines)
                if fits or size <= MIN_FONT:
                    break
                size = max(MIN_FONT, size - 0.5)
            if not fits:
                errors.append(f"Свой дизайн: {name} — текст не помещается даже шрифтом {MIN_FONT:g} пт")
                continue
            blocks.append((e, lines, font, size))
    # данные, которые нельзя молча потерять
    types = {e.type for e in s.design.elements}
    if needs_code and "barcode" not in types:
        errors.append("Свой дизайн: добавьте блок «Штрихкод»")
    if (marks or item.eac) and "marks" not in types:
        errors.append("Свой дизайн: у строки есть знаки — добавьте блок «Знаки»")
    if not errors and not blocks and not code and not (marks_at and marks_at[1]):
        errors.append("Наклейка пустая: в блоках нет ни одного значения")
    if errors:
        return None, list(dict.fromkeys(errors))
    return {"design": True, "blocks": blocks, "code": code, "marks": marks_at, "item": item,
            "size": min((b[3] for b in blocks), default=s.font_size)}, []


def plan_label(item: Item, s: Settings, part: str) -> tuple:
    """План одной этикетки: (план, ошибки)."""
    if s.design:
        return plan_design(item, s)
    w, h = label_size(s)
    m = s.margins
    iw, ih = w - m.left - m.right, h - m.top - m.bottom
    regular, bold = FONTS[s.font]
    errors = []
    if iw <= 5 or ih <= 5:
        return None, ["Поля не оставляют места на этикетке"]
    lines_in = texts(item, s, part)
    bad = missing_glyphs([t for t, _ in lines_in], regular)
    if bad:
        errors.append(f"В шрифте нет символов: {bad[:20]}")

    code = None
    if item.kind != "care" and part != "info":
        error = barcodes.validate(item.symbology, item.code)
        if error:
            return None, errors + [error]
        _, modules = barcodes.bars(item.symbology, item.code)
        total = modules + sum(barcodes.QUIET[item.symbology])
        module = min(s.module, iw / total)
        if s.mode == "thermal":
            module = math.floor(module / DOT + EPS) * DOT  # кратно точке принтера: штрихи не «плывут»
        if module < MIN_MODULE - EPS:
            return None, errors + [f"Штрихкод не помещается по ширине: нужно не меньше {total * MIN_MODULE + m.left + m.right:.1f} мм"]
        digits = min(8.0, max(6.0, s.font_size))
        dw = pdfmetrics.stringWidth(item.code, regular, digits)  # пункты
        if dw > iw * mm:
            digits = digits * iw * mm / dw
        if digits < MIN_FONT:
            return None, errors + ["Подпись кода не помещается по ширине"]
        code = {"module": module, "total": total, "digits": digits, "digits_h": digits * 1.2 * PT}
    elif item.kind == "care" and not lines_in and not item.pictograms:
        errors.append("Наклейка пустая: добавьте текст или знаки")

    unknown = [p for p in item.pictograms if p not in symbols.PICTOGRAMS]
    if unknown:
        errors.append("Неизвестный знак")
    marks = [p for p in item.pictograms if p in symbols.PICTOGRAMS] if part != "code" else []
    eac = item.eac and part != "code"
    per_row = max(1, int((iw + 1) // (PICT + 1)))
    n_marks = len(marks) + (1 if eac else 0)
    marks_h = math.ceil(n_marks / per_row) * (PICT + 1) if n_marks else 0
    if errors:
        return None, errors

    def text_block(size):
        out = [(line, b) for t, b in lines_in for line in wrap(t, bold if b else regular, size, iw * mm)]
        return out, len(out) * size * s.line_spacing * PT

    bar = s.bar_height
    size = s.font_size
    while True:
        lines, text_h = text_block(size)
        code_h = bar + code["digits_h"] + 1 if code else 0
        if text_h + marks_h + code_h <= ih + EPS:
            break
        if size > MIN_FONT:            # сначала уменьшаем шрифт
            size = max(MIN_FONT, size - 0.5)
        elif code and bar > MIN_BAR:   # потом — высоту штрихов
            bar = max(MIN_BAR, bar - 1)
        else:
            return None, [f"Не помещается по высоте: нужно ещё {text_h + marks_h + code_h - ih:.1f} мм. "
                          "Увеличьте этикетку, уменьшите текст или разделите код и сведения"]
    if code:
        code["bar"] = bar
    return {"lines": lines, "size": size, "marks": marks, "eac": eac, "per_row": per_row, "code": code, "item": item}, []


def plan(items: list, s: Settings, only: int = None) -> list:
    """Все этикетки партии по порядку: [(номер строки, план, копий)]."""
    if only is not None and only >= len(items):
        raise LayoutError([{"row": -1, "errors": ["Такой строки нет"]}])
    page_grid(s)
    if s.design:
        general = check_design(s)
        if general:
            raise LayoutError([{"row": -1, "errors": general}])
    chosen = [(i, it) for i, it in enumerate(items) if only is None or i == only]
    total = sum(it.copies * (2 if s.split and it.kind != "care" else 1) for _, it in chosen)
    if total > MAX_LABELS:
        raise LayoutError([{"row": -1, "errors": [f"Слишком большая партия: {total} этикеток, за раз не больше {MAX_LABELS}"]}])
    out, failed = [], []
    for i, item in chosen:
        parts = ("code", "info") if s.split and item.kind != "care" else ("all",)
        plans, errors = [], []
        for part in parts:
            p, e = plan_label(item, s, part)
            plans.append(p)
            errors += [x for x in e if x not in errors]
        if errors:
            failed.append({"row": i, "errors": errors})
            continue
        for _ in range(item.copies):
            out += [(i, p) for p in plans]
    if failed:
        raise LayoutError(failed)
    return out


def _draw_code(c, p, s, x, y, iw):
    """Штрихи и подпись; (x, y) — левый нижний угол блока, пункты."""
    code, item = p["code"], p["item"]
    bars, _ = barcodes.bars(item.symbology, item.code)
    module = code["module"] * mm
    left = x + (iw - code["total"] * module) / 2 + barcodes.QUIET[item.symbology][0] * module
    base = y + code["digits_h"] * mm
    if s.mode == "thermal":  # начало кода — тоже на точке принтера (отсчёт от левого края), иначе края штрихов плывут
        left = round(left / (DOT * mm)) * DOT * mm
    for start, width in bars:
        # штрих на волос у́же: край ровно на границе точки растеризатор иначе закрашивает вместе с соседней
        c.rect(left + start * module + TRIM * mm, base, width * module - 2 * TRIM * mm, code["bar"] * mm, stroke=0, fill=1)
    c.setFont(FONTS[s.font][0], code["digits"])
    c.drawCentredString(x + iw / 2, y + code["digits"] * 0.25, item.code)


def _draw_mark(c, name, mx, my):
    if name == "EAC":
        c.saveState()
        c.setLineWidth(0.6)
        c.rect(mx, my, PICT * mm, PICT * mm, stroke=1, fill=0)
        c.setFont(FONTS["sans"][1], 6)
        c.drawCentredString(mx + PICT * mm / 2, my + PICT * mm / 2 - 2.2, "EAC")
        c.restoreState()
    else:
        symbols.draw(c, name, mx, my, PICT * mm)


def _draw_design(c, p, s, x, y):
    top = y + label_size(s)[1] * mm
    for e, lines, font, size in p["blocks"]:
        left, width, line_top = x + e.x * mm, e.w * mm, top - e.y * mm
        c.setFont(font, size)
        for text in lines:
            line_top -= size * s.line_spacing
            base = line_top + size * (s.line_spacing - 1) / 2 + size * 0.22
            if e.align == "center":
                c.drawCentredString(left + width / 2, base, text)
            elif e.align == "right":
                c.drawRightString(left + width, base, text)
            else:
                c.drawString(left, base, text)
    if p["code"]:
        e = p["code"]["at"]
        _draw_code(c, p, s, x + e.x * mm, top - (e.y + e.h) * mm, e.w * mm)
    if p["marks"]:
        e, names, per_row = p["marks"]
        for n, name in enumerate(names):
            _draw_mark(c, name, x + (e.x + (n % per_row) * (PICT + 1)) * mm,
                       top - (e.y + (n // per_row) * (PICT + 1) + PICT) * mm)


def _draw_label(c, p, s, x, y):
    """Одна этикетка, (x, y) — левый нижний угол, пункты."""
    if p.get("design"):
        return _draw_design(c, p, s, x, y)
    w, h = label_size(s)
    m = s.margins
    ix, iw = x + m.left * mm, (w - m.left - m.right) * mm
    top, bottom = y + (h - m.top) * mm, y + m.bottom * mm
    code = p["code"]
    if code:
        code_h = (code["bar"] + code["digits_h"]) * mm
        if s.code_position == "top":
            _draw_code(c, p, s, ix, top - code_h, iw)
            top -= code_h + 1 * mm
        else:
            _draw_code(c, p, s, ix, bottom if p["lines"] or p["marks"] or p["eac"] else (bottom + top - code_h) / 2, iw)
    size = p["size"]
    for text, is_bold in p["lines"]:
        c.setFont(FONTS[s.font][1 if is_bold else 0], size)
        top -= size * s.line_spacing
        c.drawString(ix, top + size * (s.line_spacing - 1) / 2 + size * 0.22, text)
    marks = p["marks"] + (["EAC"] if p["eac"] else [])
    for n, name in enumerate(marks):
        mx = ix + (n % p["per_row"]) * (PICT + 1) * mm
        my = top - (n // p["per_row"] + 1) * (PICT + 1) * mm
        _draw_mark(c, name, mx, my)


def render(labels: list, s: Settings) -> bytes:
    pw, ph, cols, rows = page_grid(s)
    w, h = label_size(s)
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=(pw * mm, ph * mm), pageCompression=1)
    c.setTitle("Этикетки")
    c.setViewerPreference("PrintScaling", "None")  # просьба печатать 100 %
    per_page = cols * rows
    for n, (_, p) in enumerate(labels):
        if n and n % per_page == 0:
            c.showPage()
        if s.mode == "thermal":
            x, y = 0.0, 0.0
        else:
            col, row = (n % per_page) % cols, (n % per_page) // cols
            x = (s.page_margins.left + col * (w + s.gap_x)) * mm
            y = (ph - s.page_margins.top - h - row * (h + s.gap_y)) * mm
            if s.cut_lines:
                c.saveState()
                c.setLineWidth(0.3)
                c.setDash(2, 2)
                c.setStrokeGray(0.55)
                c.rect(x, y, w * mm, h * mm, stroke=1, fill=0)
                c.restoreState()
        _draw_label(c, p, s, x, y)
    c.showPage()
    c.save()
    return buf.getvalue()


def pages(labels: list, s: Settings) -> int:
    _, _, cols, rows = page_grid(s)
    return math.ceil(len(labels) / (cols * rows))
