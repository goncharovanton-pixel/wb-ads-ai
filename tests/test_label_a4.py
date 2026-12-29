"""Лист А4 → термопринтер (agents-hq#319, п. 2): коды читаются независимым декодером, соседи не попадают в страницу."""
import dataclasses
import io

import pypdfium2
import pytest
import zxingcpp
from reportlab.graphics.barcode import code128
from reportlab.lib.pagesizes import A4
from reportlab.lib.units import mm
from reportlab.pdfgen import canvas

from app import config, main  # noqa: F401  сначала приложение, потом его роутеры
from app.labels import a4
from test_labels_stage2 import api, world  # noqa: F401  фикстуры: пользователи и вход


def sheet(codes, cols=2, rows=2, rotate=0, note=False) -> bytes:
    """Лист с наклейками по сетке; None — пустая ячейка."""
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    pw, ph = A4
    w, h = pw / cols, ph / rows
    for n, code in enumerate(codes):
        if code is None:
            continue
        x, y = (n % cols) * w, ph - (n // cols + 1) * h
        bar = code128.Code128(code, barWidth=0.4 * mm, barHeight=30 * mm, quiet=False)
        bar.drawOn(c, x + (w - bar.width) / 2, y + h / 2)
        c.drawString(x + 10 * mm, y + 10 * mm, f"order {code}")
    if rotate:
        c.setPageRotation(rotate)
    if note:
        c.linkURL("https://example.invalid/", (10, 10, 50, 50))
    c.showPage()
    c.save()
    return buf.getvalue()


def read(pdf: bytes, dpi: int) -> list:
    doc = pypdfium2.PdfDocument(pdf)
    out = []
    for i in range(len(doc)):
        image = doc[i].render(scale=dpi / 72).to_pil()
        out.append((sorted(x.text for x in zxingcpp.read_barcodes(image)), doc[i].get_size(), image.convert("L")))
    return out


@pytest.mark.parametrize("dpi", [203, 300])
@pytest.mark.parametrize("size", [(100, 150), (150, 120)])  # второй — с полосами по краям: там соседей быть не должно
def test_one_sticker_per_page_in_order(dpi, size):
    codes = ["ORDER-0001", "ORDER-0002", None, "ORDER-0004"]
    data, info = a4.convert(sheet(codes), 2, 2, *size)
    assert info["labels"] == 3 and info["empty"] == 1
    pages = read(data, dpi)
    assert [p[0] for p in pages] == [["ORDER-0001"], ["ORDER-0002"], ["ORDER-0004"]]
    scale = min(size[0] * mm / (A4[0] / 2), size[1] * mm / (A4[1] / 2))
    for _, (w, h), image in pages:
        side = int((w - A4[0] / 2 * scale) / 2 * dpi / 72) - 1   # полоса вне ячейки: соседние наклейки не видны
        if side > 0:
            for x in (0, image.width - side):
                assert image.crop((x, 0, x + side, image.height)).getextrema()[0] == 255
        assert abs(w - size[0] * mm) < 0.1 and abs(h - size[1] * mm) < 0.1


def test_bad_files_and_grids():
    good = sheet(["A1"])
    for content, grid, size, message in (
            (b"not a pdf", (2, 2), (100, 150), "не PDF"),
            (b"%PDF-1.4 broken", (2, 2), (100, 150), "не открывается"),
            (b"%PDF-" + b"0" * a4.MAX_FILE, (2, 2), (100, 150), "больше"),
            (sheet([None]), (2, 2), (100, 150), "пустые"),
            (good, (1, 1), (58, 40), "мала"),
            (good, (2, 2), (120, 75), "мала"),
            (sheet(["A1"], rotate=90), (2, 2), (100, 150), "повёрнута"),
            (sheet(["A1"], note=True), (2, 2), (100, 150), "пометки")):
        with pytest.raises(a4.A4Fault, match=message):
            a4.convert(content, *grid, *size)


def test_endpoint_switch_auth_and_limits(api, monkeypatch):  # noqa: F811
    call, _ = api
    form = {"cols": "2", "rows": "2", "width": "100", "height": "150"}
    files = {"file": ("a.pdf", sheet(["A1", "A2"]), "application/pdf")}
    assert call("POST", "a4", data=form, files=files).status_code == 404       # выключено по умолчанию
    monkeypatch.setattr(config, "settings", dataclasses.replace(config.settings, label_a4=True))
    r = call("POST", "a4", data=form, files=files)
    assert r.status_code == 200 and r.headers["x-labels"] == "2" and r.headers["x-empty"] == "2"
    assert r.headers["cache-control"] == "no-store" and r.content.startswith(b"%PDF-")
    assert call("POST", "a4", None, data=form, files=files).status_code == 401
    assert call("POST", "a4", data={**form, "cols": "9"}, files=files).status_code == 422
    r = call("POST", "a4", data=form, files={"file": ("a.pdf", b"x", "application/pdf")})
    assert r.status_code == 422 and "не PDF" in r.json()["detail"]
