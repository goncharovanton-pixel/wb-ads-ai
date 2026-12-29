"""База налога в «Сравнить товары», эмуляция Chromium (agents-hq#332). Не проверка на реальном телефоне."""
import pytest

pytest.importorskip("playwright.sync_api")
from test_browser import Tab, _serve, browser  # noqa: E402,F401


@pytest.fixture(scope="module")
def site(tmp_path_factory):
    p, url = _serve(tmp_path_factory.mktemp("compare"))
    yield url
    p.kill()


@pytest.mark.parametrize("size", [(390, 844), (1440, 900)])
def test_tax_base_choice_is_shown_and_saved(browser, site, size):  # noqa: F811
    t = Tab(browser, site, size)
    p = t.p
    p.goto(site + "compare")
    for k, v in (("budget", "100000"), ("tax_rate", "6"), ("buyout", "100"), ("orders_per_day", "2"), ("commission", "0"),
                 ("delivery_fwd", "0"), ("spp", "25")):
        p.fill(f"#common [data-k={k}]", v)
    first = p.locator(".cand").first
    first.locator("[data-k=price]").fill("1000")
    first.locator("[data-k=cost]").fill("100")
    card = p.locator("#out .card", has_text="Товар 1")
    for base, shown, tax in (("revenue", "1 000,00", "60,00"), ("buyer", "750,00", "45,00"), ("manual", "500,00", "30,00")):
        p.select_option("#common [data-k=tax_base]", base)
        p.fill("#common [data-k=tax_base_amount]", "500" if base == "manual" else "")
        p.click("#calc")
        p.wait_for_function("([n]) => document.querySelector('#out .card')?.innerText.replace(/\\u00a0/g,' ').includes('на выкуп\\n' + n)", arg=[tax])
        text = card.inner_text().replace("\u00a0", " ")
        assert "допущение" in text and shown in text and "Разные базы налога" in text and "45,00" in text and "60,00" in text
    assert p.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    p.click("#save")
    p.wait_for_function("document.querySelector('#msg').textContent === 'Сохранено'")
    p.reload()
    p.wait_for_selector("#sets option:nth-child(2)", state="attached")
    p.select_option("#sets", index=1)
    p.click("#open")
    p.wait_for_function("document.querySelector('#common [data-k=tax_base]').value === 'manual'")
    assert p.input_value("#common [data-k=tax_base_amount]") == "500"
    assert not t.errors
