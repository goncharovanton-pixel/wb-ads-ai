"""Редактор наклейки в эмуляторе Chromium (agents-hq#319). Не проверка на реальном телефоне или принтере."""
import pytest

pytest.importorskip("playwright.sync_api")
from test_browser import Tab, _serve, browser  # noqa: E402,F401


@pytest.fixture(scope="module")
def site(tmp_path_factory):
    mp = pytest.MonkeyPatch()
    mp.setenv("LABEL_EDITOR", "true")
    p, url = _serve(tmp_path_factory.mktemp("editor"))
    mp.undo()
    yield url
    p.kill()


@pytest.mark.parametrize("size", [(390, 844), (1440, 900)])
def test_editor_move_save_reopen_preview(browser, site, size):  # noqa: F811
    t = Tab(browser, site, size)
    p = t.p
    p.goto(site + "labels")
    p.fill("#rows [data-k=code]", "2000000000015")
    p.fill("#rows [data-k=name]", "Свеча тестовая")
    p.click("#designDetails > summary")
    p.click("#designStart")
    assert p.locator("#canvas .blk").count() == 4 and p.locator("#canvas .blk.bad").count() == 0
    name = p.locator("#canvas .blk").first
    assert "Свеча тестовая" in name.inner_text()

    name.focus()
    p.keyboard.press("ArrowDown")  # наезжает на соседний блок
    assert p.locator("#canvas .blk.bad").count() == 2 and p.input_value("#designProps [data-k=y]") == "3"
    p.click("[data-act=preview]")
    p.wait_for_selector("#msg.err")
    assert "накладываются" in p.inner_text("#msg")
    name.focus()
    p.keyboard.press("ArrowUp")

    box, before = name.bounding_box(), p.input_value("#designProps [data-k=w]")
    handle = name.locator("i").bounding_box()  # тянем за уголок внутрь
    p.mouse.move(handle["x"] + 5, handle["y"] + 5)
    p.mouse.down()
    p.mouse.move(handle["x"] - box["width"] / 3, handle["y"] + 5, steps=5)
    p.mouse.up()
    width = p.input_value("#designProps [data-k=w]")
    assert float(width) < float(before)

    p.click("[data-act=preview]")
    p.wait_for_selector("#preview:not([hidden])")
    p.click("#layoutsBox > summary")
    title = f"Дизайн {size[0]}"
    p.fill("#layoutName", title)
    p.click("[data-act=save]")
    p.wait_for_selector(f"text=Сохранено: «{title}»")
    p.reload()
    p.click("#layoutsBox > summary")
    p.locator("#layoutList .line", has_text=title).locator("[data-act=layout-open]").click()
    p.wait_for_selector(f"text=Открыт макет «{title}»")
    if not p.locator("#canvas .blk").count():
        p.click("#designDetails > summary")
    p.locator("#canvas .blk").first.focus()
    assert p.input_value("#designProps [data-k=w]") == width
    assert p.evaluate("document.documentElement.scrollWidth <= window.innerWidth")

    p.once("dialog", lambda d: d.accept())
    p.click("#designClear")
    assert p.locator("#designTools").is_hidden() and p.locator("#designStart").is_visible()

    for preset in ("58x40", "40x30", "58x30", "75x120", "100x150"):  # заготовка годится для каждого размера
        p.select_option("#settings [data-k=preset]", preset)
        p.click("#designStart")
        assert p.locator("#canvas .blk.bad").count() == 0, preset
        p.click("[data-act=preview]")
        p.wait_for_selector("#preview:not([hidden])")
        p.once("dialog", lambda d: d.accept())
        p.click("#designClear")
    assert not t.errors
    t.ctx.close()
