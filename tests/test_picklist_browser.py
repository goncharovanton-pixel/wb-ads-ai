"""Лист подбора в эмуляторе Chromium (agents-hq#319). Не проверка на реальном телефоне или принтере."""
import pytest

pytest.importorskip("playwright.sync_api")
from test_browser import Tab, _serve, browser  # noqa: E402,F401


@pytest.fixture(scope="module")
def site(tmp_path_factory):
    mp = pytest.MonkeyPatch()
    mp.setenv("LABEL_PICKLIST", "true")
    p, url = _serve(tmp_path_factory.mktemp("picklist"))
    mp.undo()
    yield url
    p.kill()


@pytest.mark.parametrize("size", [(390, 844), (1440, 900)])
def test_picklist_errors_block_then_download(browser, site, size):  # noqa: F811
    t = Tab(browser, site, size)
    p = t.p
    p.goto(site + "labels")
    p.click("#pickDetails > summary")

    def choose(text):
        p.set_input_files("#pickFile", {"name": "o.csv", "mimeType": "text/csv", "buffer": text.encode()})

    choose("Заказ;Артикул\n;ART-1\n")
    p.wait_for_selector("#pickMsg.err")
    assert p.locator("#pickPdf").is_disabled() and "Нет номера заказа" in p.inner_text("#pickList")
    choose("Заказ;Артикул;Количество\nA-1;<img src=x>;2\n")
    p.wait_for_selector("text=штук: 2")
    assert "<img src=x>" in p.inner_text("#pickList") and not p.locator("#pickList img").count()
    with p.expect_download() as d:
        p.click("#pickPdf")
    assert d.value.path().read_bytes().startswith(b"%PDF")
    assert p.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    assert not t.errors
    t.ctx.close()
