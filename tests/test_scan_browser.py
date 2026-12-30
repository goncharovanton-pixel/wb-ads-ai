"""Проверка сборки в эмуляторе Chromium (agents-hq#319). Сканер изображается вводом с клавиатуры."""
import pytest

pytest.importorskip("playwright.sync_api")
from test_browser import Tab, _serve, browser  # noqa: E402,F401

FILE = "Номер заказа;Стикер;Штрихкод;Количество\nA-1;S-1;2000000000015;2\nA-2;S-2;2000000000022;1\n"


@pytest.fixture(scope="module")
def site(tmp_path_factory):
    mp = pytest.MonkeyPatch()
    mp.setenv("LABEL_SCAN", "true")
    p, url = _serve(tmp_path_factory.mktemp("scan"))
    mp.undo()
    yield url
    p.kill()


@pytest.mark.parametrize("size", [(390, 844), (1440, 900)])
def test_scan_flow_rejects_wrong_and_double(browser, site, size):  # noqa: F811
    t = Tab(browser, site, size)
    p = t.p
    p.on("dialog", lambda d: d.accept())
    p.goto(site + "labels/scan")
    p.set_input_files("#file", {"name": "s.csv", "mimeType": "text/csv", "buffer": FILE.encode()})
    p.wait_for_selector("#scan", state="visible")

    def scan(code, expect, key="Enter"):
        p.fill("#scan", code)
        p.press("#scan", key)
        assert expect in p.inner_text("#result"), code

    scan("2000000000015", "Сначала отсканируйте")
    scan("S-9", "не из этой поставки")
    scan("S-1", "сканируйте товар")
    scan("2000000000022", "Не тот товар")
    scan("2000000000015", "Сначала отсканируйте")  # после ошибки выбор сброшен
    scan("S-1", "сканируйте товар")
    scan("ZZZ", "не из этой поставки")
    scan("2000000000015", "Сначала отсканируйте")
    scan("A-1", "сканируйте товар", "Tab")
    scan("2000000000015", "ещё 1 шт")
    scan("2000000000015", "Заказ A-1 собран")
    scan("2000000000015", "Сначала отсканируйте")
    scan("S-1", "уже собран")
    assert "штук 2 из 3" in p.inner_text("#count")
    p.reload()
    p.wait_for_selector("#scan", state="visible")
    assert "штук 2 из 3" in p.inner_text("#count")  # восстановление
    p.click("#undo")
    assert "штук 1 из 3" in p.inner_text("#count")
    p.set_input_files("#file", {"name": "s.csv", "mimeType": "text/csv", "buffer": FILE.encode()})
    p.wait_for_function("document.querySelector('#result').textContent.includes('уже открыта')")
    assert "штук 1 из 3" in p.inner_text("#count")
    assert t.overflow() <= 0 and t.errors == []
    p.click("[data-act=forget]")
    assert not p.is_visible("#scan")
    t.ctx.close()


def test_off_by_default(browser, tmp_path):  # noqa: F811
    proc, url = _serve(tmp_path)
    try:
        t = Tab(browser, url)
        t.p.goto(url + "labels/scan")
        t.p.wait_for_selector("#off", state="visible")
        r = t.ctx.request.post(url + "api/labels/scan", headers={"Authorization": "Bearer " + t.token},
                               multipart={"file": {"name": "s.csv", "mimeType": "text/csv", "buffer": FILE.encode()}})
        assert r.status == 404
        t.ctx.close()
    finally:
        proc.kill()
