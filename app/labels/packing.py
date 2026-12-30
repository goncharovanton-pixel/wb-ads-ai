"""Упаковочный лист грузоместа (короб или палета) — PDF A4, по листу на место (agents-hq#319, п. 2).

Всё берётся из введённого пользователем: номер поставки, склад, число мест и, по желанию, файл состава.
Это памятка на грузоместо, а не официальный стикер или QR поставки: кодов здесь не создаётся.
Ничего не сохраняется и не отправляется."""
import asyncio
import io
import re
from datetime import datetime

from fastapi import APIRouter, Depends, File, Form, UploadFile
from fastapi.responses import JSONResponse, Response
from reportlab.lib.units import mm
from reportlab.pdfgen import canvas

from .. import config
from ..auth import Principal
from ..main import auth
from . import files, layout
from .api import _LOCK, NO_STORE

router = APIRouter(prefix="/api/labels/packing")

OFF = "Упаковочные листы выключены на этом сервере: попросите включить LABEL_PACKING"
MAX_PLACES = 100
MAX_LINES = 1000
MAX_PAGES = 300
MAX_ERRORS = 50
KINDS = {"box": "Короб", "pallet": "Палета"}
HEADERS = {"место": "place", "артикул продавца": "vendor_code", "штрихкод": "code", "код": "code",
           "название": "name", "цвет": "color", "размер": "size", "количество": "quantity"}
TITLES = {"place": "Место", "vendor_code": "Артикул продавца", "code": "Штрихкод", "name": "Название",
          "color": "Цвет", "size": "Размер", "quantity": "Количество"}
LIMITS = {"vendor_code": 100, "code": 64, "name": 250, "color": 100, "size": 60}

W, H, M = 210, 297, 12  # мм
# заголовок столбца, поле, ширина в мм
TABLE = (("Артикул", "vendor_code", 38), ("Название", "name", 58), ("Цвет / размер", "variant", 30),
         ("Штрихкод", "code", 40), ("Шт.", "quantity", 20))
BOTTOM = 26  # мм: ниже таблица не заходит — там итоги
SIZE, LEAD, PAD = 9, 4.2, 1.5


def _text(value) -> str:
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if isinstance(value, datetime):
        value = value.strftime("%d.%m.%Y")
    return "" if value is None else " ".join(str(value).split())


def parse(content: bytes, filename: str, places: int) -> dict:
    """{lines: [...], errors: [{line, errors}]}. С любой ошибкой лист не строится."""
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
    head = [HEADERS.get(_text(v).casefold()) for v, _ in rows[0]]
    columns = {i: f for i, f in enumerate(head) if f}
    found = list(columns.values())
    if len(set(found)) != len(found):
        raise files.ImportFault("Заголовок повторяется")
    if "place" not in found or "quantity" not in found or not {"vendor_code", "code"} & set(found):
        raise files.ImportFault("В первой строке нужны «Место», «Количество» и «Артикул продавца» или «Штрихкод»")
    lines, errors, count = [], [], 0
    for line, row in enumerate(rows[1:], 2):
        cells = {f: row[i] for i, f in columns.items() if i < len(row)}
        if all(_text(v) == "" for v, _ in cells.values()):
            continue
        count += 1
        if count > MAX_LINES:
            raise files.ImportFault(f"Строк с данными больше {MAX_LINES} — разделите файл")
        item, wrong = _line(cells, places, name.endswith(".csv"))
        if wrong:
            errors.append({"line": line, "errors": wrong})
        else:
            lines.append(item)
    if not count:
        raise files.ImportFault("В файле нет строк с данными")
    if not errors:
        empty = sorted(set(range(1, places + 1)) - {x["place"] for x in lines})
        if empty:  # пустой лист среди заполненных — скорее всего пропущенная строка
            shown = ", ".join(map(str, empty[:20])) + (" …" if len(empty) > 20 else "")
            errors.append({"line": 0, "errors": [f"Нет состава для мест: {shown}"]})
    return {"lines": lines, "errors": errors}


def _line(cells: dict, places: int, from_csv: bool) -> tuple:
    out, errors = dict.fromkeys(TITLES, ""), []
    for field, (value, formula) in cells.items():
        title = TITLES[field]
        if formula or (from_csv and str(value).lstrip().startswith("=")):
            errors.append(f"«{title}»: формулы не выполняются — замените значением")
            continue
        if field == "code" and isinstance(value, (int, float)):
            # у числа Excel теряет ведущие нули: однозначны только 13 цифр
            if not float(value).is_integer() or len(str(int(value))) != 13:
                errors.append("«Штрихкод» записан числом, ведущие нули могли пропасть — задайте формат «Текстовый»")
                continue
        text = _text(value)
        if field == "code" and re.fullmatch(r"\d+([.,]\d+)?[eE]\+\d+", text):
            errors.append("«Штрихкод» записан в виде 4,6E+12: цифры потеряны")
            continue
        if len(text) > LIMITS.get(field, 20):
            errors.append(f"«{title}»: слишком длинное значение")
            continue
        out[field] = text
    if errors:
        return None, errors
    if not out["vendor_code"] and not out["code"]:
        errors.append("Нет ни артикула, ни штрихкода")
    for field, top, message in (("place", places, f"«Место»: целое от 1 до {places}"),
                                ("quantity", 100000, "«Количество»: целое от 1 до 100000")):
        value = out[field]
        if re.fullmatch(r"[0-9]{1,6}", value) and 1 <= int(value) <= top:
            out[field] = int(value)
        else:
            errors.append(message)
    return (None, errors) if errors else (out, [])


def _rows(lines: list) -> list:
    """Строки таблицы с переносами: [(ячейки, высота в мм)]."""
    out = []
    for item in lines:
        values = {**item, "quantity": str(item["quantity"]),
                  "variant": " / ".join(x for x in (item["color"], item["size"]) if x)}
        cells = [layout.wrap(values[f], "WBSans", SIZE, (w - 2 * PAD) * mm) for _, f, w in TABLE]
        out.append((cells, max(1, *map(len, cells)) * LEAD + 2 * PAD))
    return out


def render(supply: str, warehouse: str, seller: str, kind: str, places: int, lines: list) -> bytes:
    head = [("Поставка", supply), ("Склад", warehouse)] + ([("Продавец", seller)] if seller else [])
    missing = layout.missing_glyphs([supply, warehouse, seller] + [v for x in lines for v in x.values()
                                                                   if isinstance(v, str)], "WBSans")
    if missing:
        raise files.ImportFault(f"Шрифт не содержит знаков: {missing}")
    wrapped = [layout.wrap(f"{title}: {value}", "WBSans-Bold", 14, (W - 2 * M) * mm) for title, value in head]
    top = H - M - 16 - 6.5 * sum(map(len, wrapped)) - 4  # мм: верх таблицы

    pages = []  # (место, строки)
    for place in range(1, places + 1):
        chunk, y = [], top - 8
        for row in _rows([x for x in lines if x["place"] == place]):
            if chunk and y - row[1] < BOTTOM:
                pages.append((place, chunk))
                chunk, y = [], top - 8
            chunk.append(row)
            y -= row[1]
        pages.append((place, chunk))
        if len(pages) > MAX_PAGES:
            raise files.ImportFault(f"Получается больше {MAX_PAGES} листов — разделите поставку")

    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=(W * mm, H * mm), pageCompression=1)
    c.setTitle("Упаковочные листы")
    for n, (place, chunk) in enumerate(pages):
        own = [i for i, p in enumerate(pages) if p[0] == place]
        y = H - M - 8
        c.setFont("WBSans-Bold", 26)
        c.drawString(M * mm, y * mm, f"{KINDS[kind]} {place} из {places}")
        if len(own) > 1:
            c.setFont("WBSans", 11)
            c.drawRightString((W - M) * mm, y * mm, f"лист {own.index(n) + 1} из {len(own)}")
        y -= 10
        c.setFont("WBSans-Bold", 14)
        for part in wrapped:
            for text in part:
                c.drawString(M * mm, y * mm, text)
                y -= 6.5
        if lines:
            y = _table(c, top, chunk)
            total = [x["quantity"] for x in lines if x["place"] == place]
            if n == own[-1]:
                c.setFont("WBSans-Bold", 12)
                c.drawString(M * mm, (y - 7) * mm, f"Всего в месте: {sum(total)} шт., строк: {len(total)}")
        else:
            c.setFont("WBSans", 12)
            c.drawString(M * mm, (top - 6) * mm, "Состав:")
            c.setLineWidth(0.4)
            for k in range(1, 16):
                c.line(M * mm, (top - 6 - 11 * k) * mm, (W - M) * mm, (top - 6 - 11 * k) * mm)
        c.setFont("WBSans", 8)
        c.drawString(M * mm, M * mm, "Памятка на грузоместо. Не заменяет официальный стикер и QR поставки.")
        c.showPage()
    c.save()
    return buf.getvalue()


def _table(c, top: float, rows: list) -> float:
    """Шапка и строки от верха top (мм); возвращает нижний край."""
    c.setLineWidth(0.4)
    y = top
    header = [([title], w) for title, _, w in TABLE]
    for cells, height, font in [([t for t, _ in header], 8, "WBSans-Bold")] + [(*r, "WBSans") for r in rows]:
        x = M
        c.setFont(font, SIZE)
        for cell, (_, _, width) in zip(cells, TABLE):
            c.rect(x * mm, (y - height) * mm, width * mm, height * mm, stroke=1, fill=0)
            for k, text in enumerate(cell):
                c.drawString((x + PAD) * mm, (y - PAD - LEAD * (k + 1) + 1) * mm, text)
            x += width
        y -= height
    return y


def _fail(message: str, status: int = 422) -> JSONResponse:
    return JSONResponse({"detail": message}, status_code=status, headers=NO_STORE)


@router.get("")
async def options(user: Principal = Depends(auth)):
    return {"enabled": config.settings.label_packing, "max_places": MAX_PLACES}


@router.post("/pdf")
async def pdf(supply: str = Form(""), warehouse: str = Form(""), seller: str = Form(""), kind: str = Form("box"),
              places: str = Form(""), file: UploadFile = File(None), user: Principal = Depends(auth)):
    if not config.settings.label_packing:
        return _fail(OFF, 404)
    supply, warehouse, seller = (" ".join(v.split()) for v in (supply, warehouse, seller))
    if not supply or not warehouse:
        return _fail("Укажите номер поставки и склад")
    if max(len(supply), len(warehouse), len(seller)) > 120:
        return _fail("Номер поставки, склад и продавец — не длиннее 120 знаков")
    if kind not in KINDS:
        return _fail("Грузоместо: короб или палета")
    if not re.fullmatch(r"[0-9]{1,3}", places) or not 1 <= int(places) <= MAX_PLACES:
        return _fail(f"Число мест: целое от 1 до {MAX_PLACES}")
    content = await file.read(files.MAX_FILE + 1) if file else None

    def work():
        with _LOCK:
            data = parse(content, file.filename or "", int(places)) if file else {"lines": [], "errors": []}
            if data["errors"]:
                return JSONResponse({"detail": "Исправьте файл состава — неполные листы не строятся",
                                     "errors": data["errors"][:MAX_ERRORS]}, status_code=422, headers=NO_STORE)
            out = render(supply, warehouse, seller, kind, int(places), data["lines"])
            return Response(out, media_type="application/pdf", headers={
                **NO_STORE, "Content-Disposition": 'attachment; filename="packing-list.pdf"'})
    try:
        return await asyncio.to_thread(work)
    except files.ImportFault as e:
        return _fail(str(e))
