"""Лист подбора FBS (agents-hq#319, п. 3). Только синтетика."""
import io

import pypdfium2
import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook

from app import config, main
from app.labels import files, picklist

HEAD = "Номер заказа;Артикул продавца;Название;Цвет;Размер;Штрихкод;Количество"


def csv(*lines, head=HEAD):
    return "\n".join((head, *lines)).encode("utf-8-sig")


def text(pdf: bytes) -> list:
    doc = pypdfium2.PdfDocument(pdf)
    try:
        return [p.get_textpage().get_text_bounded() for p in doc]
    finally:
        doc.close()


def test_same_variant_is_summed_variants_are_separate():
    d = picklist.parse(csv("A-1;ART-1;Свеча;белый;S;00042;2", "A-2;ART-1;;белый;S;00042;", "A-2;ART-1;Свеча;белый;M;00043;1"), "o.csv")
    assert not d["errors"] and (d["orders"], d["units"]) == (2, 4)
    assert [(i["size"], i["quantity"], i["code"], i["name"]) for i in d["items"]] == [("M", 1, "00043", "Свеча"), ("S", 3, "00042", "Свеча")]
    assert d["items"][1]["orders"] == {"A-1": 2, "A-2": 1}
    page, = text(picklist.render(d))
    for part in ("Лист подбора", "ART-1", "белый / M", "00042", "A-1 × 2", "заказов 2 · штук 4"):
        assert part in page


@pytest.mark.parametrize("line, error", [
    (";ART-1;;;;;1", "Нет номера заказа"),
    ("A-1;;Свеча;;;;1", "непонятно, что брать"),
    ("A-1;ART-1;;;;;0", "Количество"),
    ("A-1;ART-1;;;;;1,5", "Количество"),
    ('="0012";ART-1;;;;;1', "формулы"),
    ("A-1;ART-1;;;;4,6E+12;1", "цифры потеряны"),
    ("A-1;ART-1;;;;;100000", "Количество"),
])
def test_bad_line_is_reported(line, error):
    d = picklist.parse(csv(line), "o.csv")
    assert error in d["errors"][0]["errors"][0] and d["errors"][0]["line"] == 2 and not d["items"]


def test_duplicates_and_ambiguity_are_errors():
    d = picklist.parse(csv("A-1;ART-1;Свеча;;S;111;1", "A-1;ART-1;Свеча;;S;111;1", "A-2;ART-1;Свеча;;M;111;1", "A-3;ART-1;Воск;;S;111;1"), "o.csv")
    assert [(r["line"], r["errors"][0].split()[0]) for r in d["errors"]] == [(3, "Этот"), (4, "Штрихкод"), (5, "Название")]


@pytest.mark.parametrize("content, name", [(b"", "o.csv"), (b"x", "o.pdf"), (csv(), "o.csv"), (b"not a zip", "o.xlsx"),
                                           (csv("A;B", head="Номер заказа;Название"), "o.csv"),
                                           (csv("A;B;C", head="Артикул;Артикул продавца;Заказ"), "o.csv"),
                                           (csv(*(f"A{n};X" for n in range(1001)), head="Заказ;Артикул"), "o.csv"),
                                           (b"x" * (files.MAX_FILE + 1), "o.csv")])
def test_bad_file_is_refused(content, name):
    with pytest.raises(files.ImportFault):
        picklist.parse(content, name)


def test_xlsx_numbers_do_not_lose_digits():
    wb = Workbook()
    ws = wb.active
    ws.append(["Заказ", "Артикул", "Штрихкод", "Количество"])
    ws.append([3141592653, 77, 2000000000015, 3])
    ws.append([1234567890123456, "A", None, 1])
    ws.append([5, "A", 42, 1])
    ws.append([6, "=B2", None, 1])
    out = io.BytesIO()
    wb.save(out)
    d = picklist.parse(out.getvalue(), "o.xlsx")
    assert d["items"][0]["orders"] == {"3141592653": 3} and d["items"][0]["code"] == "2000000000015"
    assert [r["line"] for r in d["errors"]] == [3, 4, 5]


def test_long_list_keeps_every_order_across_pages():
    orders = [f"ORD-{n:04d}" for n in range(400)]
    lines = [f"{o};ONE;Одна позиция;;;;1" for o in orders]
    lines += [f"X-{n};ART-{n:03d};" + "Очень длинное название товара " * 6 + ";;;;1" for n in range(120)]
    pages = text(picklist.render(picklist.parse(csv(*lines), "o.csv")))
    whole = "".join(pages)
    assert len(pages) > 3 and "(продолжение)" in whole
    assert all(o in whole for o in orders) and all(f"ART-{n:03d}" in whole for n in range(120))
    assert f"лист {len(pages)} из {len(pages)}" in pages[-1]


@pytest.fixture()
def client():
    main.app.dependency_overrides[main.auth] = lambda: None
    yield TestClient(main.app)
    main.app.dependency_overrides.clear()


def post(client, path, content):
    return client.post("/api/labels/picklist/" + path, files={"file": ("o.csv", content, "text/csv")})


def test_api_switch_and_refusal_of_partial_list(client, monkeypatch):
    good = csv("A-1;ART-1;;;;;1")
    for path in ("check", "pdf"):
        assert post(client, path, good).status_code == 404  # выключено по умолчанию
    monkeypatch.setattr(config, "settings", config.settings.__class__(label_picklist=True))
    assert post(client, "check", good).json()["units"] == 1
    r = post(client, "pdf", good)
    assert r.headers["content-type"] == "application/pdf" and r.headers["cache-control"] == "no-store"
    r = post(client, "pdf", csv("A-1;ART-1;;;;;1", ";ART-2;;;;;1"))
    assert r.status_code == 422 and r.json()["errors"][0]["line"] == 3


def test_api_needs_login():
    assert post(TestClient(main.app), "pdf", csv("A-1;ART-1;;;;;1")).status_code == 401
