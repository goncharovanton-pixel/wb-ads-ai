"""Импорт партии из XLSX/CSV, шаблон и выгрузка.

Файл — недоверенные данные: размеры ограничены до распаковки, макросы, внешние ссылки и DTD отклоняются,
формулы не вычисляются. Разбор ничего не сохраняет: строки возвращаются на предпросмотр."""
import csv
import io
import re
import zipfile
from datetime import datetime

from openpyxl import Workbook, load_workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Font
from openpyxl.utils import get_column_letter
from pydantic import ValidationError

from . import barcodes
from .schema import MAX_ROWS, Item

MAX_FILE = 2 * 1024 * 1024
MAX_UNPACKED = 20 * 1024 * 1024
MAX_PARTS = 100
MAX_SCAN = 2000  # строк файла, включая пустые
# заголовок в файле -> поле строки
COLUMNS = (("Тип", "kind"), ("Вид кода", "symbology"), ("Код", "code"), ("Название", "name"),
           ("Артикул продавца", "vendor_code"), ("Артикул маркетплейса", "mp_code"), ("Цвет", "color"),
           ("Размер", "size"), ("Копий", "copies"), ("Бренд", "brand"), ("Страна", "country"),
           ("Состав", "composition"), ("Дата изготовления", "made_on"), ("Годен до", "best_before"),
           ("Свободные поля", "extra"), ("Сертификат", "certificate"), ("Номер короба", "box_number"),
           ("Количество в коробе", "quantity"))
KINDS = {"": "product", "товар": "product", "короб": "box", "паллета": "box", "уход": "care"}
SYMBOLS = {"ean13": "ean13", "code128": "code128", "code39": "code39"}


class ImportFault(Exception):
    pass


def _check_zip(content: bytes) -> None:
    try:
        z = zipfile.ZipFile(io.BytesIO(content))
        parts = z.infolist()
        if len(parts) > MAX_PARTS or sum(p.file_size for p in parts) > MAX_UNPACKED:
            raise ImportFault("Файл слишком большой после распаковки")
        for p in parts:
            name = p.filename.lower()
            if "vbaproject" in name or "externallink" in name:
                raise ImportFault("Макросы и внешние ссылки не принимаются — сохраните как обычный .xlsx")
            if name.endswith((".xml", ".rels", ".vml")):
                data = z.read(p)  # не больше объявленного file_size
                if b"\0" in data or b"<!DOCTYPE" in data or b"<!ENTITY" in data:
                    raise ImportFault("Файл содержит недопустимую разметку")
    except ImportFault:
        raise
    except Exception:  # повреждённый архив падает по-разному: zlib, шифрование, неизвестное сжатие
        raise ImportFault("Это не файл .xlsx или он повреждён")


def _xlsx(content: bytes) -> list:
    """Строки листа: [[(значение, это_формула)]]."""
    _check_zip(content)
    try:
        wb = load_workbook(io.BytesIO(content), read_only=True, data_only=False, keep_links=False)
        try:
            out = []
            for _, row in zip(range(MAX_SCAN + 1), wb.worksheets[0].iter_rows(max_col=40)):
                out.append([(c.value, getattr(c, "data_type", "") == "f") for c in row])
            return out
        finally:
            wb.close()
    except ImportFault:
        raise
    except Exception:  # openpyxl на испорченном файле бросает что угодно
        raise ImportFault("Не удалось прочитать файл .xlsx")


def _csv(content: bytes) -> list:
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = content.decode("cp1251", errors="replace")  # так сохраняет русский Excel
    if "\0" in text:
        raise ImportFault("Это не текстовый файл CSV")
    head = text.split("\n", 1)[0]
    delimiter = max(";,\t", key=head.count)
    try:  # strict: незакрытая кавычка не склеивает строки файла в одну ячейку
        return [[(v, False) for v in row] for _, row in
                zip(range(MAX_SCAN + 1), csv.reader(io.StringIO(text), delimiter=delimiter, strict=True))]
    except csv.Error:
        raise ImportFault("Не удалось прочитать CSV: проверьте кавычки — возможно, одна не закрыта")


def _item(cells: dict, from_csv: bool = False) -> tuple:
    """(строка или None, ошибки)."""
    errors, values = [], {}
    for field, (value, formula) in cells.items():
        title = next(t for t, f in COLUMNS if f == field)
        # в CSV тип ячейки неизвестен: код вида ="0012…" — это формула, а не значение штрихкода
        if formula or (from_csv and field == "code" and str(value).lstrip().startswith("=")):
            errors.append(f"«{title}»: формулы не выполняются — замените значением")
            continue
        if value is None:
            continue
        if field == "code" and isinstance(value, (int, float)):
            # у числа Excel теряет ведущие нули; целые 13 цифр однозначны, остальное переспрашиваем
            whole = isinstance(value, int) or value.is_integer()
            if not whole or len(str(int(value))) != 13:
                errors.append("«Код» записан числом, ведущие нули могли пропасть — задайте ячейке формат «Текстовый»")
                continue
            value = int(value)
        if isinstance(value, datetime):
            value = value.strftime("%d.%m.%Y")
        if isinstance(value, float) and value.is_integer():
            value = int(value)
        text = str(value) if field in ("extra", "code") else str(value).strip()
        if text:
            values[field] = text
    if re.fullmatch(r"\s*\d+([.,]\d+)?[eE]\+\d+\s*", values.get("code", "")):
        errors.append("«Код» записан в виде 4,6E+12: цифры потеряны — задайте столбцу формат «Текстовый» и внесите код заново")
    kind = KINDS.get(values.get("kind", "").casefold())
    if kind is None:
        errors.append("«Тип»: товар, короб или уход")
    values["kind"] = kind or "product"
    code = values.get("code", "")
    raw = values.get("symbology", "").casefold().replace("-", "").replace(" ", "")
    if raw and raw not in SYMBOLS:
        errors.append("«Вид кода»: EAN-13, Code 128 или Code 39")
    values["symbology"] = SYMBOLS.get(raw) or ("ean13" if len(code) == 13 and code.isdigit() else "code128")
    copies = values.get("copies", "1")
    values["copies"] = int(copies) if re.fullmatch(r"[0-9]{1,4}", copies) else copies
    if errors:
        return None, errors
    try:
        item = Item.model_validate(values, strict=True)
    except ValidationError as e:
        titles = {f: t for t, f in COLUMNS}
        return None, [f"«{titles.get(str(x['loc'][0]), x['loc'][0])}»: " +
                      ("копий — целое от 1 до 500" if x["loc"][0] == "copies" else "слишком длинное значение")
                      for x in e.errors()]
    if item.kind != "care":  # строку с неверным кодом добавить можно — исправить в таблице
        error = barcodes.validate(item.symbology, item.code)
        if error:
            errors.append(error)
        elif not raw and re.fullmatch(r"[0-9]{12}", item.code) and barcodes.validate("ean13", "0" + item.code) == "":
            errors.append("«Код» из 12 цифр: если это EAN-13, пропал ведущий ноль — проверьте (иначе будет Code 128)")
    return item.model_dump(), errors


def parse(content: bytes, filename: str) -> list:
    """[{line, item | None, errors}] — по строке файла."""
    if len(content) > MAX_FILE:
        raise ImportFault("Файл больше 2 МБ")
    name = filename.lower()
    if name.endswith(".xlsx"):
        rows = _xlsx(content)
    elif name.endswith(".csv"):
        rows = _csv(content)
    else:
        raise ImportFault("Принимаются только .xlsx и .csv")
    if len(rows) > MAX_SCAN:
        raise ImportFault(f"В файле больше {MAX_SCAN} строк")
    if not rows:
        raise ImportFault("Файл пустой")
    known = {t.casefold(): f for t, f in COLUMNS}
    head = [str(v or "").strip().casefold() for v, _ in rows[0]]
    columns = {i: known[h] for i, h in enumerate(head) if h in known}
    if "name" not in columns.values() and "code" not in columns.values():
        raise ImportFault("В первой строке нужны заголовки из шаблона («Код», «Название» …)")
    if len(set(columns.values())) != len(columns):
        raise ImportFault("Заголовок повторяется")
    out = []
    for line, row in enumerate(rows[1:], 2):
        cells = {f: row[i] for i, f in columns.items() if i < len(row)}
        if all(v is None or str(v).strip() == "" for v, _ in cells.values()):
            continue
        item, errors = _item(cells, name.endswith(".csv"))
        out.append({"line": line, "item": item, "errors": errors})
        if len(out) > MAX_ROWS:
            raise ImportFault(f"Строк с данными больше {MAX_ROWS} — разделите файл")
    if not out:
        raise ImportFault("В файле нет строк с данными")
    return out


def workbook(items: list) -> bytes:
    """Шаблон (items=[]) или выгрузка партии. Все значения — текст: формула из названия не выполнится."""
    wb = Workbook()
    ws = wb.active
    ws.title = "Этикетки"
    ws.append([t for t, _ in COLUMNS])
    for c in ws[1]:
        c.font = Font(bold=True)
    kinds = {"product": "товар", "box": "короб", "care": "уход"}
    for r, item in enumerate(items, 2):
        for n, (_, field) in enumerate(COLUMNS, 1):
            value = item.get(field, "")
            value = kinds[value] if field == "kind" else value
            if value != "" and field != "copies":
                value = ILLEGAL_CHARACTERS_RE.sub("", str(value))
            cell = ws.cell(r, n, value)
            if field != "copies":
                cell.data_type, cell.number_format = "s", "@"
    for n, (title, field) in enumerate(COLUMNS, 1):
        ws.column_dimensions[get_column_letter(n)].width = max(14, len(title) + 4)
        if field != "copies" and not items:  # пустые ячейки шаблона — текстовые: нули не пропадут
            for r in range(2, MAX_ROWS + 2):
                ws.cell(r, n).number_format = "@"
    ws.freeze_panes = "A2"
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()
