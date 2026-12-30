"""Свои коды маркировки (agents-hq#319, п. 4). Только выдуманные коды."""
from dataclasses import replace

import pypdfium2
import pytest
import zxingcpp

from app import config, main  # noqa: F401 — main раньше marking: модуль берёт из него проверку входа
from app.labels import files, marking
from test_labels_stage2 import api, world  # noqa: F401

GS = "\x1d"
GTIN = "04600000000015"


def kiz(serial="Ab1!\"%&'()*+,-./", gtin=GTIN, tail=("91EE06", "92" + "aZ0+/=" * 7 + "==")):
    return GS.join(["01" + gtin + "21" + serial, *tail])


def lines(*codes):
    return "".join(c + "\r\n" for c in codes).encode()


def read(data: bytes) -> list:
    """Коды из растра настоящего PDF при 203 dpi."""
    doc = pypdfium2.PdfDocument(data)
    try:
        out = []
        for page in doc:
            found = zxingcpp.read_barcodes(page.render(scale=203 / 72).to_pil())
            assert len(found) == 1 and found[0].symbology_identifier == "]d2"
            out.append((found[0].bytes, page.get_textpage().get_text_range()))
        return out
    finally:
        doc.close()


@pytest.mark.parametrize("size", list(marking.SIZES))
def test_printed_bytes_are_exactly_the_file_bytes(size):
    codes = [kiz(), kiz("serial2", tail=("93Ab1z",)), kiz("milk", tail=("93Ab1z", "3103000353"))]
    data = marking.parse(b"\xef\xbb\xbf" + lines("]d2" + codes[0], GS + codes[1], "", codes[2]), "k.csv")
    assert not data["errors"]
    pdf, errors = marking.render(data["codes"], size)
    assert not errors
    pages = read(pdf)
    assert [b for b, _ in pages] == [c.encode() for c in codes]
    text = "".join(pages[1][1].split())  # на узкой этикетке номер переносится
    assert "GTIN" + GTIN in text and "SNserial2" in text and "Ab1z" not in text


@pytest.mark.parametrize("code, message", [
    ("01" + GTIN + "21abc91EE06", "нет разделителя GS"),
    (kiz(gtin="04600000000016"), "контрольная"),
    (kiz("a b"), "недопустимый знак"),
    (kiz("a[b"), "недопустимый знак"),
    (kiz("x" * 21), "длиннее 20"),
    (kiz() + GS, "пустая часть"),
    (kiz(tail=("91A", "91B")), "повторная"),
    (kiz(tail=("99A",)), "неизвестная"),
    ('"' + kiz() + '"', "кавычках"),
    ("4600000000015", "не код маркировки"),
])
def test_damaged_code_is_rejected_without_echo(code, message):
    error, = marking.parse(lines(code), "k.txt")["errors"]
    assert message in error["errors"][0] and "92aZ0" not in error["errors"][0]


def test_duplicates_and_file_limits():
    data = marking.parse(lines(kiz("s1"), kiz("s1", tail=("93zzzz",))), "k.txt")
    assert data["errors"] == [{"line": 2, "errors": ["повтор кода из строки 1: на две единицы один код не печатается"]}]
    for content, name in ((b"", "k.txt"), (lines(kiz()), "k.xlsx"), (b"\xff", "k.txt"),
                          (lines(*[kiz(f"s{i}", tail=("93Ab1z",)) for i in range(501)]), "k.txt"),
                          (b"x" * (marking.MAX_BYTES + 1), "k.txt")):
        with pytest.raises(files.ImportFault):
            marking.parse(content, name)


def test_products_matched_by_gtin():
    head = "Код;Название;Артикул продавца;Цвет;Размер\n"
    goods = marking.products((head + "4600000000015;Футболка;TS-1;белый;M\n").encode(), "g.csv")
    codes = marking.parse(lines(kiz("s1"), kiz("s2")), "k.txt")["codes"]
    pdf, errors = marking.render(codes, "58x40", goods)
    assert not errors and all("Футболка" in t and "TS-1" in t and "белый / M" in t for _, t in read(pdf))
    other = marking.parse(lines(kiz("s1"), kiz("s2", gtin="04600000000022")), "k.txt")["codes"]
    pdf, errors = marking.render(other, "58x40", goods)
    assert pdf == b"" and errors == [{"line": 2, "errors": ["GTIN 04600000000022 нет в файле товаров"]}]
    with pytest.raises(files.ImportFault, match="другими данными"):
        marking.products((head + "4600000000015;А;;;\n04600000000015;Б;;;\n").encode(), "g.csv")


def test_too_long_name_is_an_error_not_a_cut():
    codes = marking.parse(lines(kiz()), "k.txt")["codes"]
    goods = {GTIN: {"name": "Очень длинное название товара " * 8, "vendor_code": "", "color": "", "size": ""}}
    pdf, errors = marking.render(codes, "30x20", goods)
    assert pdf == b"" and "не помещается" in errors[0]["errors"][0]


def test_api_off_by_default_and_needs_login(api, monkeypatch):  # noqa: F811
    call, _ = api
    send = {"files": {"codes": ("k.txt", lines(kiz()), "text/plain")}, "data": {"size": "58x40"}}
    assert call("POST", "marking/pdf", who=None, **send).status_code == 401
    assert call("GET", "marking").json()["enabled"] is False
    assert call("POST", "marking/pdf", **send).status_code == 404
    monkeypatch.setattr(config, "settings", replace(config.settings, label_kiz=True))
    r = call("POST", "marking/pdf", **send)
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    assert [x for x, _ in read(r.content)] == [kiz().encode()]
    r = call("POST", "marking/pdf", files={"codes": ("k.txt", lines(kiz(), kiz()), "text/plain")})
    assert r.status_code == 422 and r.json()["errors"][0]["line"] == 2 and "92aZ0" not in r.text
