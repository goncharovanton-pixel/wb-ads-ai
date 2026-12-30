"""Коды маркировки в эмуляторе Chromium (agents-hq#319). Не проверка на реальном телефоне или принтере."""
import pytest

pytest.importorskip("playwright.sync_api")
from test_browser import Tab, _serve, browser  # noqa: E402,F401


@pytest.fixture(scope="module")
def site(tmp_path_factory):
    mp = pytest.MonkeyPatch()
    mp.setenv("LABEL_KIZ", "true")
    p, url = _serve(tmp_path_factory.mktemp("marking"))
    mp.undo()
    yield url
    p.kill()


@pytest.mark.parametrize("size", [(390, 844), (1440, 900)])
def test_marking_download_and_error(browser, site, size):  # noqa: F811
    t = Tab(browser, site, size)
    p = t.p
    p.goto(site + "labels")
    p.click("#kizBox summary")
    code = "010460000000001521abc\x1d93Ab1z\n"
    p.set_input_files("#kizForm [name=codes]", files=[{"name": "k.txt", "mimeType": "text/plain", "buffer": code.encode()}])
    with p.expect_download() as got:
        p.click("#kizForm button")
    assert got.value.suggested_filename == "marking.pdf"
    p.set_input_files("#kizForm [name=codes]", files=[{"name": "k.txt", "mimeType": "text/plain", "buffer": code.encode() * 2}])
    p.click("#kizForm button")
    p.wait_for_selector("#kizMsg.err")
    assert "повтор кода из строки 1" in p.inner_text("#kizMsg")
    assert p.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    assert not [e for e in t.errors if "422" not in str(e)]
    t.ctx.close()
