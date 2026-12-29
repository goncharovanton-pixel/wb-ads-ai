"""Этикетки, свой дизайн наклейки (agents-hq#319, п. 1). Только синтетика."""
import dataclasses

import pypdfium2
import pytest
import zxingcpp
from pydantic import ValidationError

from app import config, main  # noqa: F401  сначала приложение, потом его роутеры
from app.labels import barcodes, layout
from app.labels.schema import Item, Settings
from test_labels_stage2 import api, world  # noqa: F401  фикстуры: пользователи и вход

EAN = "001234567890" + barcodes.ean13_check("001234567890")
NAME = {"type": "field", "field": "name", "x": 2, "y": 2, "w": 54, "h": 8, "bold": True}
CODE = {"type": "barcode", "x": 2, "y": 22, "w": 54, "h": 16}


def design(*elements, **settings):
    return {"design": {"elements": list(elements)}, **settings}


def make(items, *elements, **settings):
    s = Settings(**design(*elements, **settings))
    return layout.render(layout.plan(items, s), s), s


def page(pdf, dpi, n=0):
    doc = pypdfium2.PdfDocument(pdf)
    out = doc[n].render(scale=dpi / 72).to_pil().convert("L")
    doc.close()
    return out


def ink(image, box_mm, dpi):
    crop = image.crop(tuple(int(v / 25.4 * dpi) for v in box_mm))
    return crop.point(lambda v: 255 if v < 128 else 0).getbbox()


def errors(items, *elements, **settings) -> str:
    with pytest.raises(layout.LayoutError) as e:
        make(items, *elements, **settings)
    return "; ".join(x for r in e.value.rows for x in r["errors"])


@pytest.mark.parametrize("dpi", [203, 300])
@pytest.mark.parametrize("mode", ["thermal", "a4"])
def test_code_decodes_and_blocks_stay_put(dpi, mode):
    item = Item(code=EAN, name="Свеча тестовая", color="белый")
    pdf, _ = make([item], NAME, {"type": "field", "field": "color", "caption": "Цвет:", "x": 28, "y": 12, "w": 28, "h": 5,
                                 "align": "right"}, CODE, mode=mode)
    image = page(pdf, dpi)
    assert [z.text for z in zxingcpp.read_barcodes(image)] == [EAN]
    if mode == "thermal":
        assert ink(image, (2, 2, 56, 10), dpi) and ink(image, (28, 12, 56, 17), dpi)
        assert ink(image, (0, 10.3, 58, 11.7), dpi) is None  # между блоками пусто
        assert ink(image, (0, 12, 27.5, 17), dpi) is None  # выравнивание по правому краю
        assert ink(image, (0, 17.5, 58, 21.7), dpi) is None


def test_own_text_dynamic_data_and_batch():
    items = [Item(code=EAN, vendor_code="A-1", copies=2), Item(code="TEST-42", symbology="code128", vendor_code="B-2")]
    pdf, _ = make(items, {"type": "field", "field": "vendor_code", "x": 2, "y": 2, "w": 30, "h": 6},
                  {"type": "text", "text": "Сделано вручную", "x": 2, "y": 10, "w": 40, "h": 6}, CODE)
    doc = pypdfium2.PdfDocument(pdf)
    texts = [p.get_textpage().get_text_bounded() for p in doc]
    doc.close()
    assert len(texts) == 3 and all("Сделано вручную" in t for t in texts)
    assert "A-1" in texts[0] and "A-1" in texts[1] and "B-2" in texts[2] and "B-2" not in texts[0]


def test_template_errors():
    item = [Item(code=EAN, name="Свеча")]
    assert "накладываются" in errors(item, NAME, {**CODE, "y": 9})
    assert "выходит за этикетку" in errors(item, NAME, {**CODE, "w": 60})
    assert "выходит за этикетку" in errors(item, NAME, CODE, width=40, height=30)
    assert "Штрихкод" in errors(item, NAME)
    assert "разными этикетками" in errors(item, NAME, CODE, split=True)


def test_nothing_is_cut_or_lost():
    assert "узко" in errors([Item(code=EAN)], {**CODE, "w": 20})
    assert "по высоте" in errors([Item(code=EAN)], {**CODE, "h": 9})
    assert "не помещается" in errors([Item(code=EAN, name="очень длинное название " * 10)], NAME, CODE)
    assert "Знаки" in errors([Item(code=EAN, eac=True)], CODE)
    assert "знаки не помещаются" in errors([Item(code=EAN, pictograms=["fragile", "keep_dry"])], CODE,
                                           {"type": "marks", "x": 2, "y": 2, "w": 6, "h": 6})
    assert "символов" in errors([Item(code=EAN, name="\U0001F56F")], NAME, CODE)
    assert "пустая" in errors([Item(kind="care")], NAME)


def test_marks_and_care_without_code():
    pdf, _ = make([Item(kind="care", name="Уход", pictograms=["no_wash"], eac=True)], NAME, CODE,
                  {"type": "marks", "x": 2, "y": 12, "w": 20, "h": 6})
    image = page(pdf, 203)
    assert ink(image, (2, 12, 8, 18), 203) and ink(image, (9, 12, 15, 18), 203)
    assert zxingcpp.read_barcodes(image) == []


@pytest.mark.parametrize("bad", [{**CODE, "x": -1}, {**CODE, "w": float("nan")}, {**CODE, "h": float("inf")},
                                 {**NAME, "field": "source"}, {**NAME, "unknown": 1}])
def test_schema_rejects(bad):
    with pytest.raises(ValidationError):
        Settings(**design(bad))


def test_schema_limits():
    for elements in ([CODE, CODE], [NAME] * 31, []):
        with pytest.raises(ValidationError):
            Settings(**design(*elements))


def test_switch_and_saved_layout(api, monkeypatch):  # noqa: F811
    call, _ = api
    body = {"settings": design(NAME, CODE), "items": [{"code": EAN, "name": "Свеча"}]}

    def editor(on):
        monkeypatch.setattr(config, "settings", dataclasses.replace(config.settings, label_editor=on))

    editor(False)
    assert call("GET", "options").json()["editor"] is False
    for path in ("check", "pdf", "preview", "zip"):
        r = call("POST", path, json=body)
        assert r.status_code == 422 and "LABEL_EDITOR" in r.json()["detail"], path
    plain = {"items": body["items"]}
    assert call("POST", "pdf", json=plain).status_code == 200  # без своего дизайна всё как раньше
    saved = call("POST", "layouts", json={"name": "Обычный", **plain}).json()
    assert "design" not in saved["settings"]  # такой макет откроет и предыдущая версия

    editor(True)
    assert call("GET", "options").json()["editor"] is True
    assert call("POST", "preview", json=body).headers["content-type"] == "image/png"
    x = call("POST", "layouts", json={"name": "Свой дизайн", **body}).json()
    back = call("GET", "layouts/" + x["id"]).json()
    assert [e["type"] for e in back["settings"]["design"]["elements"]] == ["field", "barcode"]
    r = call("POST", "pdf", json={"settings": back["settings"], "items": back["items"]})
    assert [z.text for z in zxingcpp.read_barcodes(page(r.content, 203))] == [EAN]
    assert call("GET", "layouts/" + x["id"], "mate").status_code == 404
