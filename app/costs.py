"""Себестоимость таблицей: шаблон Excel со всеми товарами и разбор заполненного файла (.xlsx или .csv)."""
import csv
import io
from typing import Optional

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font, PatternFill
from openpyxl.worksheet.datavalidation import DataValidation

HEAD_NM = "Артикул WB"
HEAD_ART = "Артикул продавца"
HEAD_COST = "Себестоимость единицы, ₽"
MAX_ROWS = 20000


def template(rows: list[dict]) -> bytes:
    """rows: [{"nm_id", "article", "cost_price"}]. Заполненные значения уже стоят в файле."""
    wb = Workbook()
    ws = wb.active
    ws.title = "Себестоимость"
    ws.append([HEAD_NM, HEAD_ART, HEAD_COST])
    for c in ws[1]:
        c.font = Font(bold=True)
        c.fill = PatternFill("solid", fgColor="E8EEF9")
    for r in rows:
        ws.append([r["nm_id"], r.get("article") or "", r.get("cost_price")])
    ws.column_dimensions["A"].width, ws.column_dimensions["B"].width, ws.column_dimensions["C"].width = 16, 32, 26
    ws.freeze_panes = "A2"
    dv = DataValidation(type="decimal", operator="greaterThanOrEqual", formula1="0", allow_blank=True,
                        error="Себестоимость — число от 0", showErrorMessage=True)
    ws.add_data_validation(dv)
    dv.add(f"C2:C{max(2, len(rows) + 1)}")
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _num(v) -> Optional[float]:
    if v is None or (isinstance(v, str) and not v.strip()):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).replace(" ", "").replace(" ", "").replace("₽", "").replace(",", ".")
    return float(s)


def _rows_from(content: bytes, filename: str) -> list[list]:
    if filename.lower().endswith(".csv"):
        text = content.decode("utf-8-sig", errors="replace")
        dialect = csv.Sniffer().sniff(text[:2000], delimiters=";,\t") if text.strip() else csv.excel
        return [row for row in csv.reader(io.StringIO(text), dialect)][:MAX_ROWS]
    wb = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
    ws = wb.worksheets[0]
    return [list(r) for r, _ in zip(ws.iter_rows(values_only=True), range(MAX_ROWS))]


def _find(header: list, *needles) -> Optional[int]:
    for i, h in enumerate(header):
        name = str(h or "").strip().lower()
        if any(n in name for n in needles):
            return i
    return None


def parse(content: bytes, filename: str, by_article: dict[str, int]) -> dict:
    """Читает файл. Товар ищется по артикулу WB, а если его нет — по артикулу продавца.

    Возвращает {"costs": {nm_id: цена или None (стереть)}, "errors": [...], "skipped": n}.
    Пустая ячейка себестоимости не меняет товар.
    """
    rows = _rows_from(content, filename)
    head_i = next((i for i, r in enumerate(rows[:10]) if _find(r, "себестоим") is not None), None)
    if head_i is None:
        raise ValueError(f"Не нашёл колонку «{HEAD_COST}» в первых строках файла. Скачайте шаблон и заполните его.")
    header = rows[head_i]
    i_cost, i_nm = _find(header, "себестоим"), _find(header, "артикул wb", "nm", "номенклатур")
    i_art = _find(header, "артикул продавца", "артикул поставщика", "vendor")
    if i_nm is None and i_art is None:
        raise ValueError("Нужна колонка «Артикул WB» или «Артикул продавца»")
    costs, errors, skipped = {}, [], 0
    for line, r in enumerate(rows[head_i + 1:], start=head_i + 2):
        cell = r[i_cost] if i_cost < len(r) else None
        nm = None
        if i_nm is not None and i_nm < len(r) and r[i_nm] not in (None, ""):
            try:
                nm = int(float(str(r[i_nm]).strip()))
            except ValueError:
                errors.append(f"Строка {line}: артикул WB «{r[i_nm]}» — не число")
                continue
        elif i_art is not None and i_art < len(r) and r[i_art] not in (None, ""):
            nm = by_article.get(str(r[i_art]).strip().lower())
            if nm is None:
                errors.append(f"Строка {line}: артикул продавца «{r[i_art]}» не найден среди товаров")
                continue
        if nm is None:
            continue
        try:
            value = _num(cell)
        except ValueError:
            errors.append(f"Строка {line}: себестоимость «{cell}» — не число")
            continue
        if value is None:
            skipped += 1
            continue
        if value < 0 or value > 10_000_000:
            errors.append(f"Строка {line}: себестоимость {value:g} — вне разумных пределов")
            continue
        costs[nm] = round(value, 2)
    return {"costs": costs, "errors": errors[:50], "skipped": skipped}
