"""Проверка сборки FBS сканером (agents-hq#319, п. 3): разбор файла поставки пользователя.

Только то, что есть в файле: ничего не берётся из магазина и не сохраняется на сервере. Сравнение отсканированного
идёт в браузере (static/scan.js). Любая неоднозначность — отказ всему файлу: по неполной или спорной поставке
отметки были бы недостоверны."""
import re

from . import files

MAX_LINES = 1000
MAX_QTY = 1000
# поле: (заголовок, другие принимаемые названия, наибольшая длина)
COLUMNS = {"order": ("Номер заказа", ("заказ", "номер задания", "номер отправления"), 64),
           "sticker": ("Стикер", ("код стикера",), 100),
           "code": ("Штрихкод", ("код",), 100),
           "quantity": ("Количество", ("кол-во",), 4),
           "vendor_code": ("Артикул продавца", ("артикул",), 100),
           "name": ("Название", (), 200),
           "color": ("Цвет", (), 100),
           "size": ("Размер", (), 100)}
EXACT = ("order", "sticker", "code")  # это сканируют: ни один знак не должен измениться


def _value(value, formula: bool, field: str, from_csv: bool) -> str:
    title, _, limit = COLUMNS[field]
    if formula or (from_csv and field in EXACT and str(value).lstrip().startswith("=")):
        raise ValueError(f"«{title}»: формулы не выполняются — замените значением")
    if value is None:
        return ""
    if isinstance(value, (int, float)) and field in (*EXACT, "vendor_code"):
        whole = isinstance(value, int) or value.is_integer()
        # Excel хранит 15 значащих цифр; штрихкод числом однозначен только при 13 цифрах
        if not whole or len(str(int(value))) > 15 or (field == "code" and len(str(int(value))) != 13):
            raise ValueError(f"«{title}» записан числом, цифры могли пропасть — задайте ячейке формат «Текстовый»")
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    text = str(value).strip() if field in EXACT else " ".join(str(value).split())
    if field in EXACT and re.fullmatch(r"\d+([.,]\d+)?[eE]\+\d+", text):
        raise ValueError(f"«{title}» записан в виде 4,6E+12: цифры потеряны — задайте столбцу формат «Текстовый»")
    if field in EXACT and not text.isprintable():
        raise ValueError(f"«{title}»: есть перенос строки или служебный знак — сканер такой код не совпадёт")
    if len(text) > limit:
        raise ValueError(f"«{title}»: длиннее {limit} знаков")
    return text


def _rows(content: bytes, filename: str) -> tuple:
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
    return rows, name.endswith(".csv")


def parse(content: bytes, filename: str) -> dict:
    """{orders: [{order, sticker, lines: [{code, quantity, ...}]}], errors: [{line, errors}]}."""
    rows, from_csv = _rows(content, filename)
    known = {t.casefold(): f for f, (title, other, _) in COLUMNS.items() for t in (title, *other)}
    head = [str(v or "").strip().casefold() for v, _ in rows[0]]
    columns = {i: known[h] for i, h in enumerate(head) if h in known}
    if len(set(columns.values())) != len(columns):
        raise files.ImportFault("Два столбца означают одно и то же — оставьте один")
    if not {"order", "code"} <= set(columns.values()):
        raise files.ImportFault("В первой строке нужны «Номер заказа» и «Штрихкод»")

    orders, errors, count, lines = {}, [], 0, {}
    for line, row in enumerate(rows[1:], 2):
        cells = {f: row[i] for i, f in columns.items() if i < len(row)}
        if all(v is None or str(v).strip() == "" for v, _ in cells.values()):
            continue
        count += 1
        if count > MAX_LINES:
            raise files.ImportFault(f"Строк с данными больше {MAX_LINES} — разделите файл")
        v, bad = {f: "" for f in COLUMNS}, []
        for field, (value, formula) in cells.items():
            try:
                v[field] = _value(value, formula, field, from_csv)
            except ValueError as e:
                bad.append(str(e))
        if not bad:
            if not v["order"]:
                bad.append("Нет номера заказа")
            if not v["code"]:
                bad.append("Нет штрихкода товара — сканировать будет нечего")
            qty = v["quantity"] or "1"
            if not re.fullmatch(r"[0-9]{1,4}", qty) or not 1 <= int(qty) <= MAX_QTY:
                bad.append(f"«Количество» — целое от 1 до {MAX_QTY}")
        if not bad:
            order = orders.get(v["order"])
            if order and order["sticker"] != v["sticker"]:
                bad.append(f"У заказа {v['order']} в строках разные стикеры")
            elif (twice := lines.setdefault((v["order"], v["code"]), line)) != line:
                bad.append(f"Этот штрихкод в заказе {v['order']} уже был в строке {twice}: "
                           "оставьте одну строку с нужным количеством")
        if bad:
            errors.append({"line": line, "errors": bad})
            continue
        order = orders.setdefault(v["order"], {"order": v["order"], "sticker": v["sticker"], "row": line, "lines": []})
        order["lines"].append({**{f: v[f] for f in ("code", "vendor_code", "name", "color", "size")},
                               "quantity": int(qty)})
    if not count:
        raise files.ImportFault("В файле нет строк с данными")

    # один отсканированный код должен означать ровно одно: либо один заказ, либо товар
    codes = {x["code"] for o in orders.values() for x in o["lines"]}
    owners = {}
    for o in orders.values():
        for key in {o["order"], o["sticker"]} - {""}:
            if key in codes:
                errors.append({"line": o["row"], "errors": [f"Код {key} означает и заказ, и товар"]})
            elif owners.setdefault(key, o["order"]) != o["order"]:
                errors.append({"line": o["row"], "errors": [f"Код {key} стоит у двух разных заказов"]})
    for o in orders.values():
        del o["row"]
    return {"orders": list(orders.values()), "errors": errors}
