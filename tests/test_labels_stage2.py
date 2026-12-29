"""Этикетки, этап 2 (agents-hq#318): макеты, XLSX/CSV, локальный каталог. Только синтетика."""
import asyncio
import io
import uuid
import zipfile

import pypdfium2
import pytest
import zxingcpp
from fastapi.testclient import TestClient
from openpyxl import Workbook, load_workbook

from app import main
from app.auth import Principal, hash_password, make_token
from app.db import Session, engine
from app.labels import barcodes, files
from app.models import Base, Product, Seller, User

EAN = "001234567890" + barcodes.ean13_check("001234567890")
ITEM = {"code": EAN, "name": "Парафин (вымышленный)", "vendor_code": "000123", "copies": 2}


def run(coro):
    return asyncio.run(coro)


async def _world():
    """Два аккаунта, в первом два пользователя; по кабинету WB и Ozon у первого и WB у второго."""
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.run_sync(main._ensure_columns)
    tag = uuid.uuid4().hex[:8]
    async with Session() as s:
        from app.models import Account
        other = Account(id=int(tag, 16) % 10**8 + 100, name="test", kind="tester")
        s.add(other)
        await s.flush()
        users = {}
        for key, account, role in (("boss", 1, "owner"), ("mate", 1, "manager"), ("alien", other.id, "owner")):
            u = User(login=f"{key}-{tag}", role=role, account_id=account, password_hash=hash_password("test-password"))
            s.add(u)
            await s.flush()
            users[key] = Principal(u.id, u.login, role, account)
        shops = {}
        for key, account, platform in (("wb", 1, "wb"), ("ozon", 1, "ozon"), ("alien", other.id, "wb")):
            shop = Seller(name=f"Тест {key} {tag}", account_id=account, platform=platform, token_enc="x")
            s.add(shop)
            await s.flush()
            shops[key] = shop.id
        s.add(Product(seller_id=shops["wb"], nm_id=111, vendor_code="000123", title="Свеча тестовая",
                      barcodes=f'[{{"sku": "{EAN}", "size": "S"}}, {{"sku": "TEST-ab-1", "size": "M"}}]'))
        s.add(Product(seller_id=shops["wb"], nm_id=112, vendor_code="ART-ONE", title="Воск тестовый",
                      barcodes='[{"sku": "00042", "size": "0"}]'))
        s.add(Product(seller_id=shops["ozon"], nm_id=222, vendor_code="OZ-1", title="Фитиль тестовый"))
        s.add(Product(seller_id=shops["alien"], nm_id=333, vendor_code="SECRET-ART", title="Чужой товар"))
        await s.commit()
    await engine.dispose()
    return users, shops


@pytest.fixture(scope="module")
def world():
    return run(_world())


@pytest.fixture()
def api(world):
    users, shops = world
    with_auth = TestClient(main.app)

    def call(method, path, who="boss", **kw):
        headers = {"Authorization": "Bearer " + make_token(users[who])} if who else {}
        return with_auth.request(method, "/api/labels/" + path, headers=headers, **kw)
    return call, shops


def layout(api, name="Макет", items=(ITEM,), who="boss"):
    r = api("POST", "layouts", who, json={"name": name, "items": list(items), "settings": {"height": 60}})
    assert r.status_code == 200, r.text
    return r.json()


def test_everything_needs_login(api):
    call, shops = api
    for method, path in (("GET", "layouts"), ("POST", "layouts"), ("GET", "layouts/x"), ("PUT", "layouts/x"),
                         ("DELETE", "layouts/x?version=1"), ("POST", "layouts/x/copy"), ("POST", "layouts/x/row"),
                         ("GET", "catalog"), ("GET", f"catalog/{shops['wb']}"), ("POST", f"catalog/{shops['wb']}/lookup"),
                         ("GET", "template"), ("POST", "export"), ("POST", "import")):
        assert call(method, path, None, json={}).status_code == 401, path


def test_layouts_are_private(api):
    call, _ = api
    x = layout(call, "Только мой")
    other = layout(call, "Чужой макет соседа", who="mate")
    for who in ("mate", "alien"):
        assert call("GET", "layouts/" + x["id"], who).status_code == 404
        assert call("PUT", "layouts/" + x["id"], who, json={"name": "взлом", "items": [ITEM], "version": 1}).status_code == 404
        assert call("DELETE", f"layouts/{x['id']}?version=1", who).status_code == 404
        assert call("POST", f"layouts/{x['id']}/copy", who, json={"name": "к"}).status_code == 404
        assert x["id"] not in [v["id"] for v in call("GET", "layouts", who).json()]
    # перенос в чужой макет и из чужого
    for a, b in ((x, other), (other, x)):
        r = call("POST", f"layouts/{a['id']}/row", "boss",
                 json={"row": 0, "target": b["id"], "version": 1, "target_version": 1})
        assert r.status_code == 404
    assert call("GET", "layouts/" + x["id"]).json()["name"] == "Только мой"


def test_save_search_version_copy_transfer_delete(api):
    call, _ = api
    x = layout(call, "Свечи ЗИМА", [ITEM, {**ITEM, "code": "200", "name": "черновик с ошибкой"}])
    y = layout(call, "Коробки", [{"kind": "box", "symbology": "code128", "code": "WB_1"}])
    assert (x["kind"], y["kind"], x["version"]) == ("product", "box", 1) and x["items"][0]["code"] == EAN
    assert [v["name"] for v in call("GET", "layouts?q=свечи зима").json()] == ["Свечи ЗИМА"]
    assert y["id"] in [v["id"] for v in call("GET", "layouts?kind=box").json()]

    body = {"name": "Свечи", "items": [ITEM, ITEM], "version": 1}
    assert call("PUT", "layouts/" + x["id"], json=body).json()["version"] == 2
    assert call("PUT", "layouts/" + x["id"], json={**body, "name": "старая вкладка"}).status_code == 409
    assert call("DELETE", f"layouts/{x['id']}?version=1").status_code == 409
    assert call("GET", "layouts/" + x["id"]).json()["name"] == "Свечи"

    copy = call("POST", f"layouts/{x['id']}/copy", json={"name": "Свечи — копия"}).json()
    assert copy["id"] != x["id"] and copy["items"] == call("GET", "layouts/" + x["id"]).json()["items"]

    move = {"row": 1, "target": y["id"], "version": 2, "target_version": 1, "move": True}
    assert call("POST", f"layouts/{x['id']}/row", json={**move, "target_version": 7}).status_code == 409
    assert call("POST", f"layouts/{x['id']}/row", json=move).json()["version"] == 3
    target = call("GET", "layouts/" + y["id"]).json()
    assert (len(target["items"]), target["kind"], target["version"]) == (2, "mixed", 2)
    assert call("POST", f"layouts/{x['id']}/row", json=move).status_code == 409  # повтор не дублирует
    assert call("POST", f"layouts/{x['id']}/row",
                json={**move, "row": 0, "version": 3, "target_version": 2}).status_code == 422  # последняя строка

    assert call("DELETE", f"layouts/{x['id']}?version=3").json() == {"ok": True}
    assert call("GET", "layouts/" + x["id"]).status_code == 404
    assert call("DELETE", f"layouts/{x['id']}?version=3").status_code == 404


def test_deleted_user_layouts_do_not_pass_to_next_user(api, world):
    call, _ = api
    users, _ = world
    owner = {"Authorization": "Bearer " + make_token(users["boss"])}
    c = TestClient(main.app)
    new = c.post("/api/users", headers=owner, json={"login": "temp-" + uuid.uuid4().hex[:6], "password": "test-password-1",
                                                    "role": "manager", "name": "т"}).json()
    users["temp"] = Principal(new["id"], new["login"], "manager", 1)
    x = layout(call, "Временный", who="temp")
    assert c.delete(f"/api/users/{new['id']}", headers=owner).status_code == 200

    async def left():
        from app.models import LabelLayout
        async with Session() as s:
            got = await s.get(LabelLayout, x["id"])
        await engine.dispose()
        return got
    assert run(left()) is None


def test_reprint_saved_layout_decodes(api):
    call, _ = api
    x = call("GET", "layouts/" + layout(call, "Печать")["id"]).json()
    for dpi in (203, 300):
        for _ in range(2):  # повторная печать
            r = call("POST", "pdf", json={"settings": x["settings"], "items": x["items"]})
            doc = pypdfium2.PdfDocument(r.content)
            assert len(doc) == 2 and [round(v * 25.4 / 72) for v in doc[0].get_size()] == [58, 60]
            assert [z.text for z in zxingcpp.read_barcodes(doc[1].render(scale=dpi / 72).to_pil())] == [EAN]
            doc.close()


def xlsx(*rows) -> bytes:
    wb = Workbook()
    for r in rows:
        wb.active.append(list(r))
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def upload(call, data, name="t.xlsx"):
    return call("POST", "import", files={"file": (name, data)})


def test_import_keeps_zeros_and_reports_rows(api):
    call, _ = api
    data = xlsx(("Код", "Название", "Копий", "Тип"), (EAN, "Свеча", 3, None), (None, None, None, None),
                ("00042", "Артикул с нулями", "2", None), (1234567890128, "числом 13 цифр", 1, None),
                (42, "числом короткий", 1, None), ("=1+1", "формула", 1, None), ("123", "=HYPERLINK(\"x\")", 1, None),
                ("A1", "плохие копии", 0, None), ("A1", "плохой тип", 1, "контейнер"))
    rows = upload(call, data).json()["rows"]
    got = {r["line"]: r for r in rows}
    assert got[2]["item"]["code"] == EAN and got[2]["item"]["copies"] == 3 and not got[2]["errors"]
    assert 3 not in got and got[4]["item"]["code"] == "00042" and got[4]["item"]["symbology"] == "code128"
    assert got[5]["item"]["code"] == "1234567890128"
    assert got[6]["item"] is None and "ведущие нули" in got[6]["errors"][0]
    assert got[7]["item"] is None and got[8]["item"] is None and "формулы" in got[8]["errors"][0]
    assert got[9]["item"] is None and "копий" in got[9]["errors"][0]
    assert got[10]["item"] is None and "Тип" in got[10]["errors"][0]

    # после импорта — настоящий PDF с тем же кодом
    r = call("POST", "pdf", json={"items": [got[2]["item"]], "settings": {"height": 60}})
    doc = pypdfium2.PdfDocument(r.content)
    assert [z.text for z in zxingcpp.read_barcodes(doc[0].render(scale=300 / 72).to_pil())] == [EAN]
    doc.close()


@pytest.mark.parametrize("encoding", ["utf-8-sig", "cp1251"])
def test_import_csv(api, encoding):
    call, _ = api
    data = f"Код;Название;Копий\n{EAN};Свеча;4\nx;=cmd|calc;1\n".encode(encoding)
    rows = upload(call, data, "t.csv").json()["rows"]
    assert rows[0]["item"]["code"] == EAN and rows[0]["item"]["copies"] == 4
    assert rows[1]["item"]["name"] == "=cmd|calc"  # просто текст на этикетке
    out = call("POST", "export", json={"items": [rows[0]["item"], rows[1]["item"]]}).content
    ws = load_workbook(io.BytesIO(out)).active
    assert not any(c.data_type == "f" for row in ws.iter_rows() for c in row)
    again = upload(call, out).json()["rows"]
    assert [r["item"] for r in again] == [r["item"] for r in rows]  # выгрузка читается обратно без потерь


def _zip_with(name: str, data: bytes, base: bytes = None) -> bytes:
    out = io.BytesIO(base or b"")
    with zipfile.ZipFile(out, "a" if base else "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(name, data)
    return out.getvalue()


@pytest.mark.parametrize("data,name,words", [
    (_zip_with("xl/worksheets/sheet1.xml", b" " * (21 * 1024 * 1024)), "bomb.xlsx", "распаковки"),
    (_zip_with("xl/vbaProject.bin", b"x", xlsx(("Код",), ("1",))), "m.xlsx", "Макросы"),
    (_zip_with("xl/externalLinks/externalLink1.xml", b"<a/>", xlsx(("Код",), ("1",))), "l.xlsx", "внешние"),
    (_zip_with("xl/evil.xml", b'<!DOCTYPE a [<!ENTITY b "bbbb">]><a>&b;</a>'), "d.xlsx", "разметку"),
    (b"not a zip", "x.xlsx", "повреждён"), (b"x" * (2 * 1024 * 1024 + 1), "x.csv", "2 МБ"),
    (b"a;b\n1;2\n", "x.csv", "заголовки"), ("Код\n".encode() + b"1\n" * 201, "x.csv", "200"),
    (b"1", "x.xlsm", "только"), (b"", "x.csv", "пустой"),
])
def test_import_rejects_hostile_files(api, data, name, words):
    call, _ = api
    r = upload(call, data, name)
    assert r.status_code == 422 and words in r.json()["detail"], r.text


def test_far_cell_does_not_blow_up(api):
    call, _ = api
    wb = Workbook()
    wb.active.append(["Код"])
    wb.active["A1048576"] = "1"
    out = io.BytesIO()
    wb.save(out)
    assert upload(call, out.getvalue()).status_code == 422


def test_damaged_archive_and_excel_date(api):
    from datetime import datetime
    call, _ = api
    good = bytearray(_zip_with("xl/a.xml", b"<a>" + b"1234567890" * 500 + b"</a>"))
    good[40:60] = b"\xff" * 20  # испорчен сжатый поток
    assert upload(call, bytes(good)).status_code == 422
    rows = upload(call, xlsx(("Код", "Дата изготовления"), ("A1", datetime(2026, 12, 1)))).json()["rows"]
    assert rows[0]["item"]["made_on"] == "01.12.2026"


def test_template_is_importable(api):
    call, _ = api
    data = call("GET", "template").content
    ws = load_workbook(io.BytesIO(data)).active
    assert [c.value for c in ws[1]] == [t for t, _ in files.COLUMNS] and ws["C2"].number_format == "@"
    assert "нет строк" in upload(call, data).json()["detail"]


def test_catalog_is_isolated_and_honest(api):
    call, shops = api
    assert [s["id"] for s in call("GET", "catalog", "alien").json()] == [shops["alien"]]
    assert shops["alien"] not in [s["id"] for s in call("GET", "catalog").json()]
    for path, method in ((f"catalog/{shops['wb']}", "GET"), (f"catalog/{shops['wb']}/lookup", "POST")):
        assert call(method, path, "alien", json={"lines": ["000123"]}).status_code == 404
    assert call("GET", f"catalog/{shops['alien']}").status_code == 404
    assert call("GET", "catalog/999999").status_code == 404

    found = call("GET", f"catalog/{shops['wb']}?q=свеча", "mate").json()
    assert found["total"] == 2 and [v["item"]["size"] for v in found["items"]] == ["S", "M"]
    assert [v["item"]["symbology"] for v in found["items"]] == ["ean13", "code128"]
    assert found["items"][0]["item"]["source"].startswith("WB · Тест wb")
    assert call("GET", f"catalog/{shops['wb']}?nm_id=112").json()["items"][0]["item"]["code"] == "00042"
    assert call("GET", f"catalog/{shops['wb']}?q=SECRET").json()["total"] == 0

    r = call("POST", f"catalog/{shops['wb']}/lookup",
             json={"lines": ["art-one;5", "000123", "TEST-ab-1\t2", "123", "SECRET-ART", "ART-ONE;0", " "]}).json()
    assert [(i["code"], i["copies"]) for i in r["items"]] == [("00042", 5), ("TEST-ab-1", 2)]
    assert [m["line"] for m in r["missing"]] == ["000123", "123", "SECRET-ART", "ART-ONE;0"]
    assert "вариантов: 2" in r["missing"][0]["reason"]

    ozon = call("GET", f"catalog/{shops['ozon']}").json()["items"][0]["item"]
    assert (ozon["code"], ozon["vendor_code"], ozon["mp_code"]) == ("", "OZ-1", "222")


@pytest.mark.parametrize("copies", ["²", "9" * 5000, "١"])
def test_import_odd_digits_in_copies_is_a_row_error(api, copies):
    call, _ = api
    r = upload(call, f"Код;Название;Копий\n{EAN};Свеча;{copies}\n".encode(), "t.csv")
    assert r.status_code == 200, r.text
    row = r.json()["rows"][0]
    assert row["item"] is None and "копий" in row["errors"][0]


@pytest.mark.parametrize("code,word", [('="0012345678905"', "формулы"), ("=1+1", "формулы"), ("4,6E+12", "потеряны"),
                                       ("4.60000000001e+12", "потеряны")])
def test_import_csv_does_not_print_spoiled_codes(api, code, word):
    call, _ = api
    row = upload(call, f"Код;Название\n{code};Свеча\n".encode(), "t.csv").json()["rows"][0]
    assert row["item"] is None and word in row["errors"][0]


def test_import_marks_possibly_lost_zero_and_keeps_full_code(api):
    call, _ = api
    rows = upload(call, "Код;Название\n012345678905;UPC\n0012345678905;A\n12345678905;B\n123456789010;C\n".encode()
                  + "036000291452;D\n".encode(), "t.csv").json()["rows"]
    got = {r["item"]["name"]: r for r in rows}
    assert got["A"]["item"]["code"] == "0012345678905" and not got["A"]["errors"]
    assert got["D"]["item"]["code"] == "036000291452" and "ведущий ноль" in got["D"]["errors"][0]
    assert not got["C"]["errors"]  # контрольная цифра не сходится с EAN-13 — не пугаем


def test_import_unclosed_quote_does_not_swallow_rows(api):
    call, _ = api
    r = upload(call, f'Код;Название\n"{EAN};A\n{EAN};B\n'.encode(), "t.csv")
    assert r.status_code == 422 and "кавычк" in r.json()["detail"]
