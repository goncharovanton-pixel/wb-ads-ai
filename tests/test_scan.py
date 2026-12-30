"""Разбор файла поставки для проверки сборки сканером (agents-hq#319)."""
import pytest

from app.labels import files, scan

HEAD = "Номер заказа;Стикер;Штрихкод;Количество;Название\n"


def parse(body, head=HEAD):
    return scan.parse((head + body).encode("utf-8"), "a.csv")


def test_orders_and_lines():
    out = parse("A-1;S-1;2000000000015;2;Свеча\nA-1;S-1;2000000000022;;Ваза\nA-2;;2000000000015;1;Свеча\n")
    assert out["errors"] == []
    first, second = out["orders"]
    assert (first["order"], first["sticker"], [x["quantity"] for x in first["lines"]]) == ("A-1", "S-1", [2, 1])
    assert second["sticker"] == "" and second["lines"][0]["code"] == "2000000000015"


@pytest.mark.parametrize("body,text", [
    (";S;200;1;x\n", "Нет номера заказа"),
    ("A;S;;1;x\n", "Нет штрихкода"),
    ("A;S;200;0;x\n", "Количество"),
    ("A;S;200;1.5;x\n", "Количество"),
    ('A;S;"=""001""";1;x\n', "формулы"),
    ("A;S;4,6E+12;1;x\n", "цифры потеряны"),
    ('A;S;"20\n0";1;x\n', "служебный знак"),
    ("A;S;200;1;x\nA;S;200;1;x\n", "уже был в строке 2"),
    ("A;S;200;1;x\nA;T;201;1;x\n", "разные стикеры"),
    ("A;S;200;1;x\nB;S;201;1;x\n", "у двух разных заказов"),
    ("A;S;200;1;x\nB;A;201;1;x\n", "у двух разных заказов"),
    ("A;200;200;1;x\n", "и заказ, и товар"),
    ("A;S;200;1;x\nB;T;A;1;x\n", "и заказ, и товар"),
])
def test_ambiguous_or_broken_rows_are_reported(body, text):
    assert text in " ".join(e for row in parse(body)["errors"] for e in row["errors"])


@pytest.mark.parametrize("body,head", [("", HEAD), ("A;1\n", "Номер заказа;Название\n"),
                                       ("A;A;1\n", "Номер заказа;Заказ;Штрихкод\n")])
def test_bad_file(body, head):
    with pytest.raises(files.ImportFault):
        parse(body, head)
