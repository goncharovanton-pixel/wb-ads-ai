"""Упаковочные листы коробов и палет (agents-hq#319, п. 2). Только синтетика."""
import io
from dataclasses import replace

import pypdfium2
import pytest
from openpyxl import Workbook

from app import config, main  # noqa: F401 — main раньше packing: модуль берёт из него проверку входа
from app.labels import files, packing
from test_labels_stage2 import api, world  # noqa: F401

HEAD = "Место;Артикул продавца;Штрихкод;Название;Цвет;Размер;Количество\n"
FORM = {"supply": "WB-TEST-000123", "warehouse": "Тестовый склад", "kind": "box", "places": "2"}


def csv(*rows):
    return (HEAD + "".join(r + "\n" for r in rows)).encode()


def texts(data: bytes) -> list:
    doc = pypdfium2.PdfDocument(data)
    try:
        assert all(round(v) in (595, 842) for p in doc for v in p.get_size())
        return [p.get_textpage().get_text_range() for p in doc]
    finally:
        doc.close()


def test_each_place_gets_own_content_and_total():
    data = packing.parse(csv("2;B-2;2000000000022;Ваза;;;3", "1;A-1;0012345;Свеча;белый;M;5", "1;A-3;;Набор;;;1"),
                         "x.csv", 2)
    assert not data["errors"]
    one, two = texts(packing.render("WB-1", "Склад", "ИП Тест", "box", 2, data["lines"]))
    assert "Короб 1 из 2" in one and "A-1" in one and "0012345" in one and "Всего в месте: 6 шт." in one
    assert "B-2" not in one and "Короб 2 из 2" in two and "B-2" in two and "Всего в месте: 3 шт." in two
    assert "Поставка: WB-1" in two and "Склад: Склад" in two and "ИП Тест" in two


def test_without_file_blank_lines_and_long_content_continues():
    one, = texts(packing.render("WB-1", "Склад", "", "pallet", 1, []))
    assert "Палета 1 из 1" in one and "Состав:" in one and "Всего" not in one
    lines = packing.parse(csv(*[f"1;A-{i:03d};;Товар с очень длинным названием для переноса строк {i};;;1"
                                for i in range(120)]), "x.csv", 1)["lines"]
    pages = texts(packing.render("WB-1", "Склад", "", "box", 1, lines))
    assert len(pages) > 1 and f"лист 1 из {len(pages)}" in pages[0]
    assert [sum(f"A-{i:03d}" in p for p in pages) for i in range(120)] == [1] * 120
    assert "Всего в месте: 120 шт." in pages[-1] and all("Всего" not in p for p in pages[:-1])


@pytest.mark.parametrize("row, message", [
    ("3;A;;;;;1", "от 1 до 2"), ("0;A;;;;;1", "от 1 до 2"), ("1;A;;;;;0", "Количество"), ("1;A;;;;;1,5", "Количество"),
    ("1;A;;;;;", "Количество"), ("1;;;Без кода;;;1", "ни артикула"), ("1;=A1;;;;;1", "формулы"),
    ("1;A;4,6E+12;;;;1", "потеряны"), ("1;" + "я" * 101 + ";;;;;1", "длинное")])
def test_bad_row_is_reported(row, message):
    errors = packing.parse(csv("2;B;;;;;1", row), "x.csv", 2)["errors"]
    assert errors[0]["line"] == 3 and message in "; ".join(errors[0]["errors"])


def test_file_level_refusals():
    assert "мест: 2" in packing.parse(csv("1;A;;;;;1"), "x.csv", 2)["errors"][0]["errors"][0]
    for content, name in ((b"", "x.csv"), (csv(), "x.csv"), ("Артикул продавца\nA\n".encode(), "x.csv"),
                          (csv("1;A;;;;;1"), "x.txt"), (b"broken", "x.xlsx"), (b"x" * (files.MAX_FILE + 1), "x.csv")):
        with pytest.raises(files.ImportFault):
            packing.parse(content, name, 1)
    with pytest.raises(files.ImportFault, match="знаков"):
        packing.render("WB-汉", "Склад", "", "box", 1, [])


def test_xlsx_numbers():
    wb = Workbook()
    wb.active.append(["Место", "Штрихкод", "Количество"])
    wb.active.append([1.0, 2000000000015, 4])
    wb.active.append([1, 12345, 1])
    out = io.BytesIO()
    wb.save(out)
    data = packing.parse(out.getvalue(), "x.xlsx", 1)
    assert data["lines"][0]["code"] == "2000000000015" and data["lines"][0]["quantity"] == 4
    assert data["errors"][0]["line"] == 3 and "нули" in data["errors"][0]["errors"][0]


def test_api_switch_auth_and_errors(api, monkeypatch):  # noqa: F811
    call, _ = api

    def pdf(data=FORM, **kw):
        return call("POST", "packing/pdf", data=data, **kw)

    assert call("GET", "packing").json()["enabled"] is False
    assert pdf().status_code == 404
    monkeypatch.setattr(config, "settings", replace(config.settings, label_packing=True))
    assert call("GET", "packing").json()["enabled"] is True
    r = pdf()
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store" and len(texts(r.content)) == 2
    r = pdf(files={"file": ("s.csv", csv("1;A;;;;;1", "2;B;;;;;2"))})
    assert r.status_code == 200 and "Всего в месте: 2 шт." in texts(r.content)[1]
    r = pdf(files={"file": ("s.csv", csv("1;A;;;;;x"))})
    assert r.status_code == 422 and r.json()["errors"][0]["line"] == 2
    for bad in ({"supply": " "}, {"warehouse": ""}, {"places": "101"}, {"places": "-1"}, {"kind": "bag"},
                {"supply": "9" * 121}):
        assert pdf({**FORM, **bad}).status_code == 422, bad
    assert call("GET", "packing", who=None).status_code == 401
    assert pdf(who=None).status_code == 401
