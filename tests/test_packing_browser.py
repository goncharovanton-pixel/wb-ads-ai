"""Упаковочные листы в эмуляторе Chromium (agents-hq#319). Не проверка на реальном телефоне или принтере."""
import pytest

pytest.importorskip("playwright.sync_api")
from test_browser import Tab, _serve, browser  # noqa: E402,F401


@pytest.fixture(scope="module")
def site(tmp_path_factory):
    mp = pytest.MonkeyPatch()
    mp.setenv("LABEL_PACKING", "true")
    p, url = _serve(tmp_path_factory.mktemp("packing"))
    mp.undo()
    yield url
    p.kill()


@pytest.mark.parametrize("size", [(390, 844), (1440, 900)])
def test_packing_download_and_error(browser, site, size):  # noqa: F811
    t = Tab(browser, site, size)
    p = t.p
    p.goto(site + "labels")
    p.click("#packBox summary")
    p.fill("#packForm [name=supply]", "WB-TEST-1")
    p.fill("#packForm [name=warehouse]", "Тестовый склад")
    p.fill("#packForm [name=places]", "2")
    with p.expect_download() as got:
        p.click("#packForm button")
    assert got.value.suggested_filename == "packing-list.pdf"
    p.set_input_files("#packForm [name=file]", files=[{"name": "s.csv", "mimeType": "text/csv",
                      "buffer": "Место;Артикул продавца;Количество\n1;A;1\n".encode()}])
    p.click("#packForm button")
    p.wait_for_selector("#packMsg.err")
    assert "Нет состава для мест: 2" in p.inner_text("#packMsg")
    assert p.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    assert not [e for e in t.errors if "422" not in str(e)]
    t.ctx.close()
