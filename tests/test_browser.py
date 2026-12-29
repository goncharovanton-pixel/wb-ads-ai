"""«Этикетки» и «Сравнить товары» в эмуляторе Chromium на синтетике. Нет Playwright или браузера — тесты пропускаются.

Запуск: pip install playwright && pytest tests/test_browser.py. Это не проверка на реальном телефоне."""
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.request

import pytest

pw = pytest.importorskip("playwright.sync_api")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _serve(tmp, *args):
    from cryptography.fernet import Fernet
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    env = {**os.environ, "DATABASE_URL": f"sqlite+aiosqlite:///{tmp}/t.db", "ADMIN_TOKEN": "secret-admin-token", "SECRET_KEY": Fernet.generate_key().decode(), "DRY_RUN": "true"}
    p = subprocess.Popen([sys.executable, "tests/synthetic.py", str(port), *args], cwd=ROOT, env=env)
    for _ in range(120):
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=1)
            return p, f"http://127.0.0.1:{port}/"
        except OSError:
            time.sleep(0.25)
    p.kill()
    raise RuntimeError("стенд не запустился")


@pytest.fixture(scope="module")
def base(tmp_path_factory):
    p, url = _serve(tmp_path_factory.mktemp("site"))
    yield url
    p.kill()


@pytest.fixture(scope="module")
def browser():
    with pw.sync_playwright() as p:
        exe = shutil.which("google-chrome") or shutil.which("chromium")
        try:
            b = p.chromium.launch(args=["--no-sandbox"], **({"executable_path": exe} if exe else {}))
        except Exception as e:
            pytest.skip(f"браузера нет: {e}")
        yield b
        b.close()


class Tab:
    def __init__(self, browser, base, size=(1440, 900), user="owner", **kw):
        self.ctx = browser.new_context(viewport={"width": size[0], "height": size[1]}, locale="ru-RU", timezone_id="Asia/Yekaterinburg", **kw)
        self.base, self.errors = base, []
        r = self.ctx.request.post(base + "api/login", data={"login": user, "password": user + "-pass-1"}).json()
        self.token = r["token"]
        self.ctx.add_init_script(f"localStorage.setItem('wbads_token', '{self.token}')")
        self.p = self.ctx.new_page()
        self.p.on("pageerror", lambda e: self.errors.append(str(e)))

    def go(self, hash_=""):
        self.p.goto(self.base + hash_)
        self.p.wait_for_selector("header .tool[href='/labels']", state="visible")
        return self.p

    def overflow(self):
        return self.p.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth")

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.ctx.close()
        if a[0] is None:
            assert self.errors == []


def text(p, sel):
    return p.inner_text(sel).replace("\u00a0", " ").replace("\u202f", " ")


@pytest.mark.parametrize("size", [(390, 844), (1440, 900)])
def test_labels_page(browser, base, size):
    """Этикетки (agents-hq#316): ввод, ошибка по строке, предпросмотр, PDF, партия и QR."""
    with Tab(browser, base, size=size, accept_downloads=True) as t:
        p = t.go()
        p.goto(t.base + "labels")
        p.wait_for_selector("#rows .item")
        row = p.locator("#rows .item").first
        row.locator('[data-k="code"]').fill("123")
        p.click('[data-act="preview"]')
        p.wait_for_selector(".item.bad .err")
        assert "13 цифр" in text(p, ".item.bad .err")
        row.locator('[data-k="code"]').fill("2000000000015")
        row.locator('[data-k="name"]').fill('<img src=x onerror="throw 1"> Свеча')
        p.click('[data-act="preview"]')
        p.wait_for_function("document.querySelector('#preview').naturalWidth > 0")
        with p.expect_download() as d:
            p.click('[data-act="pdf"]')
        assert d.value.suggested_filename == "labels.pdf"
        p.click('[data-tab="batch"]')
        p.click('[data-act="dup-last"]')
        assert p.locator("#rows .item").count() == 2
        with p.expect_download() as d:
            p.click('[data-act="zip"]')
        assert d.value.suggested_filename == "labels.zip"
        assert t.overflow() <= 0
        shot = os.environ.get("LABELS_SHOTS")
        if shot:
            p.click('[data-act="preview"]')
            p.wait_for_function("document.querySelector('#preview').naturalWidth > 0")
            p.screenshot(path=f"{shot}/labels-{size[0]}.png", full_page=True)
        p.click('[data-tab="qr"]')
        p.fill("#qrText", "https://example.invalid/")
        p.click('[data-act="qr"]')
        p.wait_for_function("document.querySelector('#qrimg').naturalWidth > 0")


@pytest.mark.parametrize("size", [(390, 844), (1440, 900)])
def test_labels_layouts_import_catalog(browser, base, size, tmp_path):
    """Этикетки, этап 2 (agents-hq#318): каталог, макет, конфликт вкладок, файл, повторное открытие."""
    with Tab(browser, base, size=size, accept_downloads=True) as t:
        p = t.go()
        p.on("dialog", lambda d: d.accept())
        p.goto(t.base + "labels")
        p.wait_for_selector("#rows .item")

        p.click("#catalogBox summary")
        p.wait_for_selector("#catalogList .line")
        p.locator("#catalogList input[type=checkbox]").nth(0).check()
        p.locator("#catalogList input[type=checkbox]").nth(1).check()
        p.click('[data-act="catalog-add"]')
        assert p.locator("#rows .item").count() == 2 and "Источник: WB" in text(p, "#rows")
        p.fill("#lookup", "нет-такого")
        p.click('[data-act="lookup"]')
        p.wait_for_function("document.querySelector('#catalogMsg').textContent.includes('не найден')")

        for n in range(2):  # в синтетическом каталоге штрихкодов нет: вводим вручную
            p.locator('#rows .item [data-k="code"]').nth(n).fill("2000000000015")
        name = f"Макет {size[0]}"
        p.click("#layoutsBox summary")
        p.fill("#layoutName", name)
        p.click('[data-act="save"]')
        p.wait_for_selector(f"#layoutList .line:has-text('{name}')")
        second = t.ctx.new_page()  # вторая вкладка открыла тот же макет
        second.goto(t.base + "labels")
        second.wait_for_selector("#rows .item")
        second.click("#layoutsBox summary")
        second.locator(f"#layoutList .line:has-text('{name}') [data-act=layout-open]").click()
        second.wait_for_function("document.querySelectorAll('#rows .item').length === 2")
        p.locator('#rows .item [data-k="copies"]').first.fill("3")
        p.click('[data-act="save"]')
        p.wait_for_function("document.querySelector('#layoutMsg').textContent.startsWith('Сохранено')")
        second.click('[data-act="save"]')
        second.wait_for_function("document.querySelector('#layoutMsg').textContent.includes('другой вкладке')")
        second.close()

        p.click('[data-tab="batch"]')
        p.fill("#layoutName", name + " запас")
        p.click('[data-act="save-new"]')
        p.wait_for_selector(f"#layoutList .line:has-text('{name} запас')")
        p.locator('[data-act="to-layout"]').first.click()
        p.select_option("#target", label=name)
        p.click('[data-act="row-copy-to"]')
        p.wait_for_function("document.querySelector('#msg').textContent.startsWith('Строка скопирована')")
        p.locator(f"#layoutList .line:has-text('{name} ·') [data-act=layout-open]").click()
        p.wait_for_function("document.querySelectorAll('#rows .item').length === 3")
        p.locator('[data-act="remove"]').last.click()
        p.click('[data-act="save"]')
        p.wait_for_function("document.querySelector('#layoutMsg').textContent.startsWith('Сохранено')")

        path = tmp_path / "in.csv"
        path.write_text("Код;Название;Копий\n00042;<b>из файла</b>;2\n123;=1+1;1\n", encoding="utf-8")
        p.click("#fileBox summary")
        p.set_input_files("#importFile", str(path))
        p.wait_for_selector('[data-act="import-add"]')
        assert "Строк в файле: 2" in text(p, "#importPreview") and p.locator("#importPreview b").count() == 0
        p.click('[data-act="import-add"]')
        assert p.locator("#rows .item").count() == 4
        with p.expect_download() as d:
            p.click('[data-act="export"]')
        assert d.value.suggested_filename == "labels.xlsx"

        p.locator(f"#layoutList .line:has-text('{name} ·') [data-act=layout-open]").click()
        p.wait_for_function("document.querySelectorAll('#rows .item').length === 2")
        assert p.locator('#rows .item [data-k="copies"]').first.input_value() == "3"
        p.click('[data-act="preview"]')
        p.wait_for_function("document.querySelector('#preview').naturalWidth > 0")
        assert t.overflow() <= 0
        shot = os.environ.get("LABELS_SHOTS")
        if shot:
            p.screenshot(path=f"{shot}/labels2-{size[0]}.png", full_page=True)

        p.goto(t.base + "#/shop/1/product/101")  # действие из карточки товара
        p.click('a:has-text("Создать этикетку")')
        p.wait_for_selector("#catalogList input:checked")
        assert p.locator("#catalogList .line").count() == 1


@pytest.mark.parametrize("size", [(390, 844), (1440, 900)])
def test_compare_page(browser, base, size):
    with Tab(browser, base, size=size) as t:
        p = t.go()
        p.click("header .tool[href='/compare']")
        p.wait_for_selector(".cand")
        for k, v in (("buyout", "85"), ("orders_per_day", "2"), ("commission", "20"), ("tax_rate", "6"),
                     ("delivery_fwd", "40"), ("reverse", "20"), ("spp", "25"), ("budget", "50000")):
            p.fill(f'#common [data-k="{k}"]', v)
        for i, (price, cost) in enumerate((("1000", "300"), ("900", "200"))):
            p.locator('.cand [data-k="price"]').nth(i).fill(price)
            p.locator('.cand [data-k="cost"]').nth(i).fill(cost)
        p.click("#calc")
        p.wait_for_selector("#out .card")
        assert "750" in text(p, "#out")  # цена покупателя при СПП 25 % от 1000 ₽
        assert t.overflow() <= 0
        shot = os.environ.get("LABELS_SHOTS")
        if shot:
            p.screenshot(path=f"{shot}/compare-{size[0]}.png", full_page=True)
