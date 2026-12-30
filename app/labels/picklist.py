"""Лист подбора FBS (agents-hq#319, п. 3, первая часть): PDF A4 из файла пользователя.

Только то, что есть в файле: ничего не берётся из магазина, не сохраняется и не отправляется. Неполный лист хуже
его отсутствия, поэтому при любой ошибке в строке PDF не строится."""
import io
import re

from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfgen import canvas

from . import files, layout

MAX_LINES = 1000
MAX_QTY = 10000
# поле: (заголовок в шаблоне, другие принимаемые названия, наибольшая длина)
COLUMNS = {"order": ("Номер заказа", ("заказ", "номер задания", "номер отправления"), 64),
           "vendor_code": ("Артикул продавца", ("артикул",), 100),
           "name": ("Название", (), 200),
           "color": ("Цвет", (), 100),
           "size": ("Размер", (), 100),
           "code": ("Штрихкод", ("код",), 100),
           "quantity": ("Количество", ("кол-во",), 5)}
FONT, BOLD = layout.FONTS["sans"]
SIZE, LEAD = 8.0, 3.6  # пт и шаг строки в мм
MARGIN = 10.0
# (заголовок, ширина в мм); сумма вместе с полями — 210 мм
TABLE = (("✓", 8), ("Артикул", 30), ("Название", 46), ("Цвет / размер", 24), ("Штрихкод", 30), ("Кол-во", 14),
         ("Заказы", 38))


def _value(value, formula: bool, field: str, from_csv: bool) -> str:
    title, _, limit = COLUMNS[field]
    # в CSV тип ячейки неизвестен: ="0012…" — формула, а не номер
    if formula or (from_csv and field in ("code", "order") and str(value).lstrip().startswith("=")):
        raise ValueError(f"«{title}»: формулы не выполняются — замените значением")
    if value is None:
        return ""
    if isinstance(value, (int, float)) and field in ("code", "order", "vendor_code"):
        whole = isinstance(value, int) or value.is_integer()
        # Excel хранит 15 значащих цифр; штрихкод числом однозначен только при 13 цифрах
        if not whole or len(str(int(value))) > 15 or (field == "code" and len(str(int(value))) != 13):
            raise ValueError(f"«{title}» записан числом, цифры могли пропасть — задайте ячейке формат «Текстовый»")
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    text = " ".join(str(value).split())
    if field in ("code", "order") and re.fullmatch(r"\d+([.,]\d+)?[eE]\+\d+", text):
        raise ValueError(f"«{title}» записан в виде 4,6E+12: цифры потеряны — задайте столбцу формат «Текстовый»")
    if len(text) > limit:
        raise ValueError(f"«{title}»: длиннее {limit} знаков")
    return text


def _line(cells: dict, from_csv: bool) -> tuple:
    """(значения, ошибки)."""
    values, errors = {f: "" for f in COLUMNS}, []
    for field, (value, formula) in cells.items():
        try:
            values[field] = _value(value, formula, field, from_csv)
        except ValueError as e:
            errors.append(str(e))
    if not errors:
        if not values["order"]:
            errors.append("Нет номера заказа")
        if not values["vendor_code"] and not values["code"]:
            errors.append("Нет ни артикула, ни штрихкода — непонятно, что брать с полки")
        qty = values["quantity"] or "1"
        if not re.fullmatch(r"[0-9]{1,5}", qty) or not 1 <= int(qty) <= MAX_QTY:
            errors.append(f"«Количество» — целое от 1 до {MAX_QTY}")
        else:
            values["quantity"] = int(qty)
        lost = layout.missing_glyphs([str(v) for v in values.values()], FONT)
        if lost:
            errors.append(f"В шрифте нет знаков: {lost[:20]}")
    return values, errors


def parse(content: bytes, filename: str) -> dict:
    """{items, errors, orders, units}. items — по одной строке на товар и вариант, errors — по строкам файла."""
    if len(content) > files.MAX_FILE:
        raise files.ImportFault("Файл больше 2 МБ")
    name = filename.lower()
    if name.endswith(".xlsx"):
        rows = files._xlsx(content)
    elif name.endswith(".csv"):
        rows = files._csv(content)
    else:
        raise files.ImportFault("Принимаются только .xlsx и .csv")
    if len(rows) > files.MAX_SCAN:
        raise files.ImportFault(f"В файле больше {files.MAX_SCAN} строк")
    if not rows:
        raise files.ImportFault("Файл пустой")
    known = {t.casefold(): f for f, (title, other, _) in COLUMNS.items() for t in (title, *other)}
    head = [str(v or "").strip().casefold() for v, _ in rows[0]]
    columns = {i: known[h] for i, h in enumerate(head) if h in known}
    if len(set(columns.values())) != len(columns):
        raise files.ImportFault("Два столбца означают одно и то же — оставьте один")
    if "order" not in columns.values() or not {"vendor_code", "code"} & set(columns.values()):
        raise files.ImportFault("В первой строке нужны «Номер заказа» и «Артикул продавца» или «Штрихкод»")

    items, errors, seen, codes, count = {}, [], {}, {}, 0
    for line, row in enumerate(rows[1:], 2):
        cells = {f: row[i] for i, f in columns.items() if i < len(row)}
        if all(v is None or str(v).strip() == "" for v, _ in cells.values()):
            continue
        count += 1
        if count > MAX_LINES:
            raise files.ImportFault(f"Строк с данными больше {MAX_LINES} — разделите файл")
        v, bad = _line(cells, name.endswith(".csv"))
        if not bad:
            key = (v["vendor_code"], v["color"], v["size"], v["code"])
            twice = seen.setdefault((v["order"], key), line)
            if twice != line:
                bad.append(f"Этот товар в заказе {v['order']} уже был в строке {twice}: "
                           "оставьте одну строку с нужным количеством")
            product = (v["vendor_code"], v["color"], v["size"])
            if v["code"] and product != ("", "", "") and codes.setdefault(v["code"], product) != product:
                bad.append(f"Штрихкод {v['code']} стоит у разных товаров или вариантов")
        if bad:
            errors.append({"line": line, "errors": bad})
            continue
        item = items.setdefault(key, {**{f: v[f] for f in ("vendor_code", "color", "size", "code", "name")},
                                      "quantity": 0, "orders": {}})
        if v["name"] and item["name"] and v["name"] != item["name"]:
            errors.append({"line": line, "errors": ["Название отличается от другой строки того же артикула"]})
            continue
        item["name"] = item["name"] or v["name"]
        item["quantity"] += v["quantity"]
        item["orders"][v["order"]] = v["quantity"]
    if not count:
        raise files.ImportFault("В файле нет строк с данными")
    out = sorted(items.values(), key=lambda i: (i["vendor_code"].casefold(), i["color"].casefold(),
                                                i["size"].casefold(), i["code"]))
    return {"items": out, "errors": errors, "orders": len({o for i in out for o in i["orders"]}),
            "units": sum(i["quantity"] for i in out)}


def _cells(item: dict) -> list:
    variant = " / ".join(x for x in (item["color"], item["size"]) if x)
    orders = [f"{o} × {q}" if q > 1 else o for o, q in item["orders"].items()]
    texts = ["", item["vendor_code"], item["name"], variant, item["code"], str(item["quantity"])]
    wrapped = [layout.wrap(t, FONT, SIZE, (w - 2) * mm) for t, (_, w) in zip(texts, TABLE)]
    return wrapped + [[x for o in orders for x in layout.wrap(o, FONT, SIZE, (TABLE[-1][1] - 2) * mm)]]


def render(data: dict) -> bytes:
    """PDF A4. Длинная ячейка переносится на следующую страницу — ничего не обрезается."""
    rows = [_cells(i) for i in data["items"]]
    top, bottom = 297 - MARGIN - 14, MARGIN + 4
    pages, page, y = [], [], top
    for n, cells in enumerate(rows, 1):
        start, total = 0, max(map(len, cells))
        while start < total:
            fit = int((y - bottom - 2) // LEAD)
            # строка целиком переезжает на новый лист, делится только та, что не входит и на пустой
            if page and fit < min(total - start, int((top - bottom - 7) // LEAD)):
                pages.append(page)
                page, y = [], top
                continue
            take = min(fit if page else int((top - bottom - 7) // LEAD), total - start)
            part = [c[start:start + take] for c in cells]
            if start:  # на следующем листе повторяем, что именно подбирается
                part = [cells[0], cells[1][:take], ["(продолжение)"], cells[3][:take], cells[4][:take], [], part[6]]
            page.append((y, max(take, 1) * LEAD + 2, part))
            y -= max(take, 1) * LEAD + 2
            start += take
    pages.append(page)

    out = io.BytesIO()
    c = canvas.Canvas(out, pagesize=(210 * mm, 297 * mm))
    c.setTitle("Лист подбора")
    for number, page in enumerate(pages, 1):
        c.setFont(BOLD, 13)
        c.drawString(MARGIN * mm, (297 - MARGIN - 4) * mm, "Лист подбора")
        c.setFont(FONT, SIZE)
        c.drawRightString((210 - MARGIN) * mm, (297 - MARGIN - 4) * mm,
                          f"позиций {len(rows)} · заказов {data['orders']} · штук {data['units']} · "
                          f"лист {number} из {len(pages)}")
        x = MARGIN
        c.setFont(BOLD, SIZE)
        for title, width in TABLE:
            c.drawString((x + 1) * mm, (top + 2) * mm, title)
            x += width
        c.line(MARGIN * mm, top * mm, (210 - MARGIN) * mm, top * mm)
        c.setFont(FONT, SIZE)
        for y, height, cells in page:
            x = MARGIN
            for lines, (_, width) in zip(cells, TABLE):
                for k, text in enumerate(lines):
                    c.drawString((x + 1) * mm, (y - (k + 1) * LEAD) * mm, text)
                x += width
            c.rect((MARGIN + 2) * mm, (y - 5) * mm, 4 * mm, 4 * mm)  # отметить рукой
            c.setLineWidth(0.3)
            c.line(MARGIN * mm, (y - height) * mm, (210 - MARGIN) * mm, (y - height) * mm)
            c.setLineWidth(1)
        c.showPage()
    c.save()
    return out.getvalue()
