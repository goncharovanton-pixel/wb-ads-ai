"""Печать своих, уже выданных кодов маркировки (КИЗ) как GS1 Data Matrix (agents-hq#319, п. 4).

Коды берутся только из файла пользователя и печатаются байт в байт: ничего не создаётся, не исправляется,
не сохраняется, не пишется в журналы и никуда не отправляется. Операций с «Честным знаком» и ЭДО здесь нет.
С любой ошибкой не строится ни одна этикетка; сами коды в ответы об ошибках не попадают."""
import asyncio
import io
import re

import zxingcpp
from fastapi import APIRouter, Depends, File, Form, UploadFile
from fastapi.responses import JSONResponse, Response
from reportlab.lib.units import mm
from reportlab.pdfgen import canvas

from .. import config
from ..auth import Principal
from ..main import auth
from . import files, layout
from .api import _LOCK, NO_STORE

router = APIRouter(prefix="/api/labels/marking")

OFF = "Печать кодов маркировки выключена на этом сервере: попросите включить LABEL_KIZ"
MAX_CODES = 500
MAX_BYTES = 200 * 1024
MAX_ERRORS = 50
SIZES = {"58x40": (58, 40), "58x30": (58, 30), "40x30": (40, 30), "30x20": (30, 20)}
GS = "\x1d"
# набор знаков GS1 (AI encodable character set 82): пробела, кириллицы и скобок [ ] в нём нет
ALLOWED = re.compile(r"""[!"%&'()*+,\-./0-9:;<=>?A-Z_a-z]+""")
TAIL = {"91": (1, 90), "92": (1, 90), "93": (1, 90), "3103": (6, 6)}  # что бывает после серийного номера

DOT = 25.4 / 203  # точка термопринтера 203 dpi
DOTS = (6, 5, 4, 3)  # точек на модуль; мельче трёх (0,375 мм) не печатаем
QUIET = 2  # свободное поле вокруг кода, модулей
PAD = 1.5  # мм
MIN_TEXT = 10.0  # мм: уже этого подпись не помещается


class CodeError(Exception):
    pass


def split(code: str) -> tuple:
    """(gtin, серийный номер, [(AI, значение)]) или CodeError."""
    parts = code.split(GS)
    if not all(ALLOWED.fullmatch(p) for p in parts):
        raise CodeError("есть пробел, кириллица, пустая часть или другой недопустимый знак")
    head = parts[0]
    if len(head) < 19 or head[:2] != "01" or head[16:18] != "21" or not re.fullmatch(r"\d{14}", head[2:16]):
        raise CodeError("это не код маркировки: нужны «01», 14 цифр GTIN, «21» и серийный номер")
    gtin, serial = head[2:16], head[18:]
    if _check14(gtin[:13]) != gtin[13]:
        raise CodeError("неверная контрольная цифра GTIN")
    if len(serial) > 20:
        raise CodeError("серийный номер длиннее 20 знаков — вероятно, потерян разделитель GS")
    if len(parts) < 2:
        raise CodeError("нет разделителя GS (символ 29): код обрезан или изменён при выгрузке")
    tail = []
    for part in parts[1:]:
        ai = next((a for a in TAIL if part.startswith(a)), None)
        value = part[len(ai):] if ai else ""
        if not ai or not TAIL[ai][0] <= len(value) <= TAIL[ai][1] or ai in [a for a, _ in tail]:
            raise CodeError("после серийного номера неизвестная или повторная часть")
        tail.append((ai, value))
    return gtin, serial, tail


def _check14(first13: str) -> str:
    total = sum(int(d) * (3 if n % 2 == 0 else 1) for n, d in enumerate(first13))
    return str((10 - total % 10) % 10)


def matrix(code: str, gtin: str, serial: str, tail: list) -> list:
    """Модули GS1 Data Matrix (True — чёрный). Перед выдачей символ читается обратно и сверяется с исходным кодом."""
    text = f"[01]{gtin}[21]{serial}" + "".join(f"[{ai}]{value}" for ai, value in tail)
    try:
        symbol = zxingcpp.create_barcode(text, zxingcpp.BarcodeFormat.DataMatrix, gs1=True, force_square=True)
        read = zxingcpp.read_barcodes(zxingcpp.write_barcode_to_image(symbol, scale=4))
        pixels = memoryview(zxingcpp.write_barcode_to_image(symbol, scale=1, add_quiet_zones=False)).tolist()
    except (ValueError, RuntimeError):
        raise CodeError("не удалось построить Data Matrix")
    # ]d2 — квадратный символ с признаком GS1 (FNC1) в начале
    if len(read) != 1 or read[0].bytes != code.encode("ascii") or read[0].symbology_identifier != "]d2":
        raise CodeError("прочитанный код не совпал с исходным — печатать нельзя")
    return [[v < 128 for v in row] for row in pixels]


def parse(content: bytes, filename: str) -> dict:
    """{codes: [{line, code, gtin, serial, tail}], errors: [{line, errors}]}. Код — строка файла целиком."""
    if not filename.lower().endswith((".txt", ".csv")):
        raise files.ImportFault("Коды принимаются только файлом .txt или .csv: Excel портит разделитель GS")
    if len(content) > MAX_BYTES:
        raise files.ImportFault("Файл кодов больше 200 КБ")
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise files.ImportFault("Файл кодов должен быть в UTF-8")
    codes, errors, seen = [], [], {}
    # только перевод строки: str.splitlines() разорвал бы код по самому разделителю GS
    for line, raw in enumerate(text.split("\n"), 1):
        code = raw.removesuffix("\r")
        if not code:
            continue
        if len(codes) + len(errors) >= MAX_CODES:
            raise files.ImportFault(f"Кодов больше {MAX_CODES} — разделите файл")
        # признак FNC1, который добавляет сканер или выгрузка: в символ он вносится заново
        code = code[3:] if code.startswith("]d2") else code.removeprefix(GS)
        try:
            if code.startswith('"'):
                raise CodeError("строка в кавычках: нужна выгрузка «по одному коду в строке», без кавычек")
            gtin, serial, tail = split(code)
        except CodeError as e:
            errors.append({"line": line, "errors": [str(e)]})
            continue
        first = seen.setdefault((gtin, serial), line)
        if first != line:
            errors.append({"line": line, "errors": [f"повтор кода из строки {first}: на две единицы один код не печатается"]})
            continue
        codes.append({"line": line, "code": code, "gtin": gtin, "serial": serial, "tail": tail})
    if not codes and not errors:
        raise files.ImportFault("В файле нет кодов")
    return {"codes": codes, "errors": errors}


def products(content: bytes, filename: str) -> dict:
    """Товары из обычного шаблона партии: GTIN -> строка. Неоднозначность — отказ."""
    out = {}
    for row in files.parse(content, filename):
        item = row["item"]
        if row["errors"] or not item:
            raise files.ImportFault(f"Файл товаров, строка {row['line']}: {'; '.join(row['errors'])}")
        if not re.fullmatch(r"\d{13,14}", item["code"]):
            raise files.ImportFault(f"Файл товаров, строка {row['line']}: в «Код» нужен EAN-13 или GTIN из 14 цифр")
        shown = {k: item[k] for k in ("name", "vendor_code", "color", "size")}
        if out.setdefault(item["code"].zfill(14), shown) != shown:
            raise files.ImportFault(f"Файл товаров, строка {row['line']}: тот же код уже есть с другими данными")
    return out


def _page(c, width: float, height: float, code: dict, modules: list, item: dict) -> None:
    n = len(modules) + 2 * QUIET
    fits = [d for d in DOTS if n * d * DOT <= min(height - 2 * PAD, width - 3 * PAD - MIN_TEXT)]
    if not fits:
        raise CodeError("код не помещается на этикетку — выберите размер крупнее")
    module = fits[0] * DOT
    side = n * module
    left, top = PAD + QUIET * module, (height + side) / 2 - QUIET * module
    path = c.beginPath()
    for y, row in enumerate(modules):
        for x, black in enumerate(row):
            if black:  # вектором: модуль ровно в целое число точек принтера
                path.rect((left + x * module) * mm, (top - (y + 1) * module) * mm, module * mm, module * mm)
    c.drawPath(path, stroke=0, fill=1)

    texts = []
    if item:
        texts.append((item["name"], True))
        texts.append((f"Арт. {item['vendor_code']}" if item["vendor_code"] else "", False))
        texts.append((" / ".join(x for x in (item["color"], item["size"]) if x), False))
    texts += [("GTIN " + code["gtin"], False), ("SN " + code["serial"], False)]
    texts = [(t, "WBSans-Bold" if bold else "WBSans") for t, bold in texts if t]
    if layout.missing_glyphs([t for t, _ in texts], "WBSans"):
        raise CodeError("в названии или артикуле есть знаки, которых нет в шрифте")
    x, room = 2 * PAD + side, width - side - 3 * PAD
    for size in (9, 8, 7, 6, 5):
        lines = [(part, font) for text, font in texts for part in layout.wrap(text, font, size, room * mm)]
        lead = size * layout.PT * 1.2
        # цифры GTIN и номера без нужды не разрываем; на самом мелком шрифте перенос по знакам допустим
        whole = all(layout.pdfmetrics.stringWidth(w, f, size) <= room * mm for t, f in texts for w in t.split())
        if len(lines) * lead <= height - 2 * PAD and (whole or size == 5):
            break
    else:
        raise CodeError("подпись не помещается — сократите название или выберите размер крупнее")
    y = (height + len(lines) * lead) / 2 - size * layout.PT
    for part, font in lines:
        c.setFont(font, size)
        c.drawString(x * mm, y * mm, part)
        y -= lead


def render(codes: list, size: str, items: dict = None) -> tuple:
    """(pdf, ошибки): по этикетке на код, в порядке файла."""
    width, height = SIZES[size]
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=(width * mm, height * mm), pageCompression=1)
    c.setTitle("Коды маркировки")
    errors = []
    for code in codes:
        item = None if items is None else items.get(code["gtin"])
        try:
            if items is not None and item is None:
                raise CodeError(f"GTIN {code['gtin']} нет в файле товаров")
            _page(c, width, height, code, matrix(code["code"], code["gtin"], code["serial"], code["tail"]), item)
        except CodeError as e:
            errors.append({"line": code["line"], "errors": [str(e)]})
            continue
        c.showPage()
    if errors:
        return b"", errors
    c.save()
    return buf.getvalue(), []


def _fail(message: str, status: int = 422, errors: list = None) -> JSONResponse:
    body = {"detail": message, **({"errors": errors[:MAX_ERRORS]} if errors else {})}
    return JSONResponse(body, status_code=status, headers=NO_STORE)


@router.get("")
async def options(user: Principal = Depends(auth)):
    return {"enabled": config.settings.label_kiz, "sizes": list(SIZES), "max_codes": MAX_CODES}


@router.post("/pdf")
async def pdf(codes: UploadFile = File(None), goods: UploadFile = File(None), size: str = Form("58x40"),
              user: Principal = Depends(auth)):
    if not config.settings.label_kiz:
        return _fail(OFF, 404)
    if size not in SIZES:
        return _fail("Неизвестный размер этикетки")
    if not codes:
        return _fail("Выберите файл кодов")
    content = await codes.read(MAX_BYTES + 1)
    goods_content = await goods.read(files.MAX_FILE + 1) if goods else None
    bad = "Исправьте ошибки — неполный набор этикеток не строится"

    def work():
        with _LOCK:
            data = parse(content, codes.filename or "")
            if data["errors"]:
                return _fail(bad, errors=data["errors"])
            items = products(goods_content, goods.filename or "") if goods else None
            out, errors = render(data["codes"], size, items)
            if errors:
                return _fail(bad, errors=errors)
            return Response(out, media_type="application/pdf", headers={
                **NO_STORE, "Content-Disposition": 'attachment; filename="marking.pdf"'})
    try:
        return await asyncio.to_thread(work)
    except files.ImportFault as e:
        return _fail(str(e))
