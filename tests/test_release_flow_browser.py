"""Сквозной путь выпуска: вход → главная → «Сравнить товары» → «Этикетки», подборка и макет переживают перезагрузку
(agents-hq#335). Эмуляция Chromium, не проверка на реальном телефоне."""
import pytest

pytest.importorskip("playwright.sync_api")
from test_browser import _serve, browser  # noqa: E402,F401


@pytest.fixture(scope="module")
def site(tmp_path_factory):
    p, url = _serve(tmp_path_factory.mktemp("flow"))
    yield url
    p.kill()


@pytest.mark.parametrize("size", [(375, 667), (390, 844), (1440, 900)])
def test_login_home_compare_labels(browser, site, size):  # noqa: F811
    ctx = browser.new_context(viewport={"width": size[0], "height": size[1]}, locale="ru-RU", accept_downloads=True)
    p, errors, name = ctx.new_page(), [], f"Выпуск {size[0]}"
    p.on("pageerror", lambda e: errors.append(str(e)))
    fits = lambda: p.evaluate("document.documentElement.scrollWidth <= document.documentElement.clientWidth")  # noqa: E731

    p.goto(site)
    p.fill("#login", "owner")
    p.fill("#password", "owner-pass-1")
    p.press("#password", "Enter")
    p.wait_for_selector("#sumTotal")
    assert fits()

    p.click("#view a[href='/compare']")
    p.wait_for_selector("#calc")
    for k, v in (("budget", "100000"), ("tax_rate", "6"), ("buyout", "90"), ("orders_per_day", "2"), ("commission", "20"),
                 ("delivery_fwd", "70")):
        p.fill(f"#common [data-k={k}]", v)
    first = p.locator(".cand").first
    first.locator("[data-k=price]").fill("1000")
    first.locator("[data-k=cost]").fill("250")
    p.click("#calc")
    p.wait_for_selector("#out .card")
    p.click("#save")
    p.wait_for_function("document.querySelector('#msg').textContent === 'Сохранено'")
    assert fits()

    p.goto(site + "labels")
    p.wait_for_selector("[data-act=preview]")
    p.click("[data-tab=batch]")
    row = p.locator("#rows > *").first
    row.locator("[data-k=name]").fill("Свеча ароматическая «Амбра»")
    row.locator("[data-k=code]").fill("4600000000008")
    p.click("#layoutsBox summary")
    p.fill("#layoutName", name)
    p.click("[data-act=save]")
    p.wait_for_function("n => document.querySelector('#layoutList').textContent.includes(n)", arg=name)
    with p.expect_download() as d:
        p.click("[data-act=pdf]")
    assert open(d.value.path(), "rb").read(5) == b"%PDF-"
    assert fits()

    p.reload()
    p.wait_for_selector("#layoutsBox summary")
    p.click("#layoutsBox summary")
    p.wait_for_function("n => document.querySelector('#layoutList').textContent.includes(n)", arg=name)
    p.goto(site)  # сессия сохранена: снова главная
    p.wait_for_selector("#sumTotal")
    assert errors == []
    ctx.close()
