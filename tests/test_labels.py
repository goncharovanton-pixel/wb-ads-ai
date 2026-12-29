"""Этикетки (agents-hq#316, этап 1): коды читаются независимым декодером из настоящего PDF. Только синтетика."""
import asyncio
import io
import zipfile

import pypdfium2
import pytest
import zxingcpp
from pydantic import ValidationError

from app import main  # noqa: F401  сначала приложение, потом его роутеры
from app.labels import api, barcodes, layout
from app.labels.schema import Batch, Item, QrIn, Settings

MM = 25.4 / 72
EAN = "200000000001" + barcodes.ean13_check("200000000001")
EAN_ZERO = "001234567890" + barcodes.ean13_check("001234567890")
ITEMS = [
    Item(code=EAN, name="Парафин свечной, пачка 10 кг (вымышленный пример)", vendor_code="TEST-PAR-10", size="10 кг", copies=1),
    Item(code=EAN_ZERO, name="Набор фитилей " + "очень длинное название " * 5, color="белый", size="M", copies=5),
    Item(symbology="code128", code="TEST-ab-0042", name="Форма для свечи", color="синий", size="XL", copies=20),
]


def rendered(pdf: bytes, dpi: int) -> list:
    doc = pypdfium2.PdfDocument(pdf)
    out = [(p.render(scale=dpi / 72).to_pil().convert("L"), [round(v * MM, 1) for v in p.get_size()]) for p in doc]
    doc.close()
    return out


def read(image) -> list:
    return [r.text for r in zxingcpp.read_barcodes(image)]


def pdf_of(items, **settings) -> tuple:
    s = Settings(**settings)
    labels = layout.plan(items, s)
    return layout.render(labels, s), labels, s


@pytest.mark.parametrize("size", [(58, 40), (40, 30), (58, 30), (75, 120), (100, 150), (210, 297)])
def test_thermal_sizes_decode_and_keep_margins(size):
    item = Item(code=EAN_ZERO, name="Свеча тестовая", vendor_code="А-1")
    pdf, _, _ = pdf_of([item], width=size[0], height=size[1])
    (image, page_mm), = rendered(pdf, 203)
    assert page_mm == [float(size[0]), float(size[1])]
    assert read(image) == [EAN_ZERO]
    # всё напечатанное — внутри полей 2 мм (ничего не обрезано краем)
    left, top, right, bottom = image.point(lambda v: 255 if v < 128 else 0).getbbox()
    edge = int(1.8 / 25.4 * 203)
    assert left >= edge and top >= edge and right <= image.width - edge and bottom <= image.height - edge


@pytest.mark.parametrize("symbology,value", [("ean13", EAN), ("code128", "WB_1234567890"), ("code128", "ab/CD 42~"), ("code39", "ART-42 $/+%.")])
@pytest.mark.parametrize("dpi", [203, 300])
def test_every_symbology_decodes(symbology, value, dpi):
    pdf, _, _ = pdf_of([Item(symbology=symbology, code=value)], width=100, height=60)
    assert read(rendered(pdf, dpi)[0][0]) == [value]


def test_batch_thermal_and_a4_counts():
    pdf, labels, _ = pdf_of(ITEMS, width=58, height=60)
    pages = rendered(pdf, 203)
    assert len(labels) == len(pages) == 26
    assert [read(pages[i][0]) for i in (0, 1, 6)] == [[EAN], [EAN_ZERO], ["TEST-ab-0042"]]

    pdf, labels, s = pdf_of(ITEMS, mode="a4", width=58, height=60)
    _, _, cols, rows = layout.page_grid(s)
    assert (cols, rows) == (3, 4) and layout.pages(labels, s) == 3
    sheets = rendered(pdf, 300)
    assert [p[1] for p in sheets] == [[210.0, 297.0]] * 3
    found = [t for image, _ in sheets for t in read(image)]
    assert set(found) == {EAN, EAN_ZERO, "TEST-ab-0042"}
    # на первом листе 12 этикеток — каждая ячейка читается своим кодом
    image = sheets[0][0]
    px = 300 / 25.4
    cells = [image.crop((int((8 + c * 60) * px), int((8 + r * 62) * px), int((8 + c * 60 + 58) * px), int((8 + r * 62 + 60) * px)))
             for r in range(4) for c in range(3)]
    assert [read(x) for x in cells] == [[EAN]] + [[EAN_ZERO]] * 5 + [["TEST-ab-0042"]] * 6

    pdf, _, s = pdf_of(ITEMS, mode="a4", orientation="landscape", width=58, height=60)
    assert rendered(pdf, 72)[0][1] == [297.0, 210.0]


def test_split_and_top_position_and_text_is_real():
    pdf, labels, _ = pdf_of([Item(code=EAN, name="Воск", composition="парафин", eac=True, pictograms=["keep_dry", "no_iron"], copies=2)],
                            split=True, code_position="top", seller="ИП Пример", width=75, height=60)
    assert len(labels) == 4
    pages = rendered(pdf, 300)
    assert [read(p[0]) for p in pages] == [[EAN], [], [EAN], []]
    doc = pypdfium2.PdfDocument(pdf)
    info = doc[1].get_textpage().get_text_range()
    assert "Состав: парафин" in info and "Продавец: ИП Пример" in info and "EAC" in info
    assert "EAC" not in doc[0].get_textpage().get_text_range()


def test_eac_is_off_by_default_and_box_and_care():
    assert Item().eac is False
    box = Item(kind="box", symbology="code128", code="WB_100200300", box_number="7", quantity="24")
    care = Item(kind="care", name="Уход", extra="Хранить сухим", pictograms=["wash", "recycle"])
    pdf, _, _ = pdf_of([box, care], width=100, height=150, seller_role="Поставщик", seller="ООО Пример")
    pages = rendered(pdf, 203)
    assert read(pages[0][0]) == ["WB_100200300"] and read(pages[1][0]) == []


@pytest.mark.parametrize("symbology,value,words", [
    ("ean13", EAN[:12] + str((int(EAN[12]) + 1) % 10), "контрольная"),
    ("ean13", "123", "13 цифр"), ("ean13", "20000000000a1", "только цифры"), ("ean13", "", "Не указан"),
    ("code128", "кириллица", "латиница"), ("code128", "A" * 49, "не длиннее"), ("code39", "abc", "заглавные"),
    ("code39", "A*B", "заглавные"),
])
def test_strict_validation(symbology, value, words):
    assert words in barcodes.validate(symbology, value)


def test_errors_are_per_row_and_nothing_is_cut():
    items = [ITEMS[0], Item(code="123"), Item(code=EAN, composition="состав " * 80),
             Item(symbology="code128", code="W" * 48), Item(code=EAN, name="Эмодзи 🕯"), Item(kind="care")]
    with pytest.raises(layout.LayoutError) as e:
        layout.plan(items, Settings(width=40, height=30))
    rows = {r["row"]: " ".join(r["errors"]) for r in e.value.rows}
    assert "13 цифр" in rows[1] and "высоте" in rows[2] and "ширине" in rows[3] and "символов" in rows[4] and "пустая" in rows[5]


@pytest.mark.parametrize("settings", [dict(width=211), dict(height=298), dict(width=10), dict(font_size=2), dict(module=0.1)])
def test_impossible_settings_rejected(settings):
    with pytest.raises(ValidationError):
        Settings(**settings)


def test_limits():
    with pytest.raises(layout.LayoutError) as e:
        layout.plan([Item(code=EAN, copies=500)] * 3, Settings())
    assert "не больше 1000" in e.value.rows[0]["errors"][0]
    with pytest.raises(layout.LayoutError):
        layout.plan([Item(code=EAN)], Settings(mode="a4", width=200, height=290, page_margins={"top": 40}))
    with pytest.raises(layout.LayoutError):
        layout.plan([Item(code=EAN)], Settings(width=150, height=250, orientation="landscape"))  # 250×150 шире 210
    with pytest.raises(ValidationError):
        Batch(items=[Item(code=EAN)] * 201)
    with pytest.raises(ValidationError):
        Item(code=2000000000015)  # числом нельзя: пропали бы ведущие нули
    with pytest.raises(ValidationError):
        Item(copies=501)


def run(coro):
    return asyncio.run(coro)


def test_zip_names_are_safe_and_preview_matches_pdf():
    bad = Item(code=EAN, vendor_code="../../etc/=cmd|<script>")
    z = zipfile.ZipFile(io.BytesIO(api._zip(Batch(items=[bad, ITEMS[1]], settings=Settings(height=60))).body))
    assert len(z.namelist()) == 2
    assert all("/" not in n and ".." not in n and n.endswith(".pdf") for n in z.namelist())
    assert len(rendered(z.read(z.namelist()[1]), 72)) == 5

    from PIL import Image
    png = api._preview(Batch(items=ITEMS, settings=Settings(height=60), page=2)).body
    assert read(Image.open(io.BytesIO(png))) == [EAN_ZERO]


@pytest.mark.parametrize("fmt", ["png", "jpeg", "svg"])
def test_qr(fmt):
    data = api._qr(QrIn(text="https://example.invalid/товар?a=1", format=fmt)).body
    if fmt == "svg":
        assert data.startswith(b"<?xml") and b"<script" not in data
    else:
        from PIL import Image
        assert read(Image.open(io.BytesIO(data))) == ["https://example.invalid/товар?a=1"]


def test_api_needs_login_and_nothing_is_stored():
    from fastapi.testclient import TestClient
    from app import main as m
    c = TestClient(m.app)
    body = {"items": [{"code": EAN}]}
    for path in ("check", "preview", "pdf", "zip"):
        assert c.post("/api/labels/" + path, json=body).status_code == 401, path
    assert c.post("/api/labels/qr", json={"text": "x"}).status_code == 401
    assert c.get("/api/labels/options").status_code == 401
    assert c.get("/labels").status_code == 200 and c.get("/static/labels.js").status_code == 200

    from app.auth import Principal
    m.app.dependency_overrides[m.auth] = lambda: Principal(None, "admin", "manager")
    try:
        assert c.post("/api/labels/check", json=body).json()["labels"] == 1
        r = c.post("/api/labels/pdf", json=body)
        assert r.content.startswith(b"%PDF") and r.headers["cache-control"] == "no-store"
        r = c.post("/api/labels/check", json={"items": [{"code": "1"}]})
        assert r.status_code == 422 and r.json()["rows"][0]["row"] == 0
    finally:
        m.app.dependency_overrides.clear()
