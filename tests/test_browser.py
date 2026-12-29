"""Интерфейс в эмуляторе Chromium на синтетике. Нет Playwright или браузера — тесты пропускаются.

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
SIZES = [(375, 667), (390, 844), (768, 1024), (1440, 900)]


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
def big(tmp_path_factory):
    p, url = _serve(tmp_path_factory.mktemp("big"), "big")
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

    def go(self, hash_="#/", ready="#view:not([aria-busy])"):
        self.p.goto(self.base + hash_)
        self.p.wait_for_selector(ready)
        self.p.wait_for_selector("#side a", state="attached")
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


@pytest.mark.parametrize("size", SIZES)
def test_home_fits_and_shows_the_main_things_first(browser, base, size):
    with Tab(browser, base, size) as t:
        p = t.go("#/?days=14", "#sumTotal")
        assert text(p, "#sumTotal") == "984 000 ₽" and t.overflow() <= 0
        assert "62,5%" in text(p, ".plat") and "37,5%" in text(p, ".plat") and "недоступна" in text(p, ".adline")
        box = p.locator("#issues .issue h3").first.bounding_box()
        assert box["y"] + box["height"] <= size[1], "главная проблема не на первом экране"
        opened = p.evaluate("document.querySelector('#areaFold').open")
        assert opened is (size[0] > 640)
        small = p.evaluate("""() => [...document.querySelectorAll('#view button, #view a, #view select, #view summary, header button, header a')].filter(e => {
            const r = e.getBoundingClientRect(); return r.width && r.height && getComputedStyle(e).visibility !== 'hidden' && (r.height < 43.5 || r.width < 43.5) && !e.closest('.sr'); })
            .map(e => e.className + '|' + e.textContent.trim().slice(0, 30) + '|' + Math.round(e.getBoundingClientRect().width) + 'x' + Math.round(e.getBoundingClientRect().height))""")
        if size[0] < 800:
            assert [x for x in small if "logo" not in x] == []


@pytest.mark.parametrize("size", [(375, 667), (1440, 900)])
def test_all_eight_sections_open(browser, base, size):
    with Tab(browser, base, size) as t:
        p = t.go("#/?days=14", "#sumTotal")
        names = [x.strip() for x in p.locator("#side nav a").all_inner_texts()] if size[0] > 1100 else p.evaluate("[...document.querySelectorAll('#side nav a')].map(a => a.textContent.trim())")
        assert names == ["Главная", "Товары", "Реклама", "Финансы", "Поставки", "Покупатели", "ИИ-менеджер", "Настройки",
                         "Этикетки"]  # отдельная страница /labels (agents-hq#316), не экран панели
        for i in range(8):
            if size[0] <= 1100:
                p.click("#burger")
            p.locator("#side nav a").nth(i).click()
            p.wait_for_selector("#view:not([aria-busy])")
            p.wait_for_timeout(250)
            assert "Не удалось загрузить" not in p.inner_text("#view"), names[i]
            assert t.overflow() <= 0, names[i]
            assert p.locator("#side a.on").count() == 1


OLD = ["#/shops", "#/shop/1", "#/shop/1/sales", "#/shop/1/economics", "#/shop/1/finance", "#/shop/1/ads", "#/shop/1/budgets", "#/shop/1/supply", "#/shop/1/pricing", "#/shop/1/comms",
       "#/shop/1/factors", "#/shop/1/manager", "#/shop/1/wb", "#/shop/1/feed", "#/shop/1/settings", "#/shop/1/product/101", "#/shop/1/new-campaign", "#/focus", "#/shop/2", "#/shop/2/sales",
       "#/shops/details", "#/shops/add", "#/shop/2/settings", "#/shop/2/ads", "#/shop/1/problem/deficit?days=14", "#/shop/1/campaign/501?days=14"]


@pytest.mark.parametrize("size", [(375, 667), (1440, 900)])
def test_old_addresses_still_work(browser, base, size):
    with Tab(browser, base, size) as t:
        for h in OLD:
            p = t.go(h)
            p.wait_for_timeout(150)
            body = p.inner_text("#view")
            assert len(body) > 60 and "Не удалось загрузить" not in body, (h, body[:200])
            assert t.overflow() <= 0, (h, t.overflow())


def test_filters_problem_and_back(browser, base):
    with Tab(browser, base, (390, 844)) as t:
        p = t.go("#/", "#sumTotal")
        p.select_option("[data-change=home-days]", "14")
        p.wait_for_function("document.querySelector('#sumTotal') && document.querySelector('#sumTotal').textContent.replace(/\\s/g,'') === '984000₽'")
        p.click("[data-action=home-platform][data-p=wb]")
        p.wait_for_function("document.querySelector('#sumTotal') && document.querySelector('#sumTotal').textContent.replace(/\\s/g,'') === '615000₽'")
        assert "8,0%" in text(p, ".adline") and p.locator(".shop").count() == 1
        p.click("text=Разобрать кампанию")
        p.wait_for_selector(".gcard")
        body = text(p, "#view")
        assert "3 600 ₽" in body and "ФИТИЛЬ" in body and "Себестоимость" in body and "Границы данных" in body and "только показывает данные" in body
        p.click("text=← Назад")
        p.wait_for_selector("#sumTotal")
        assert "days=14" in p.url and "platform=wb" in p.url and text(p, "#sumTotal") == "615 000 ₽"
        p.click("[data-action=home-platform][data-p=wb]")  # повторное нажатие снимает фильтр
        p.wait_for_function("document.querySelector('#sumTotal') && document.querySelector('#sumTotal').textContent.replace(/\\s/g,'') === '984000₽'")
        assert "platform" not in p.url


def test_every_link_and_button_on_home_leads_somewhere(browser, base):
    with Tab(browser, base) as t:
        p = t.go("#/?days=14", "#sumTotal")
        dead = p.evaluate("[...document.querySelectorAll('#view button')].filter(b => !b.dataset.action || !actions[b.dataset.action]).map(b => b.outerHTML.slice(0,120))")
        assert dead == []
        p.evaluate("document.querySelectorAll('#view details').forEach(d => d.open = true)")
        hrefs = p.evaluate("[...new Set([...document.querySelectorAll('#view a')].map(a => a.getAttribute('href')))]")
        pages = [h for h in hrefs if not h.startswith("#/")]
        assert len(hrefs) > 10 and pages == ["/compare"]  # единственная отдельная страница, остальное — разделы панели
        assert p.request.get(p.url.split("#")[0].rstrip("/") + "/compare").ok
        for h in [h for h in hrefs if h.startswith("#/")]:
            t.go(h)
            assert "Не удалось загрузить" not in p.inner_text("#view") and "Здесь ничего нет" not in p.inner_text("#view"), h
            if "/shop/" in h and "days=" in h:
                assert "days=14" in h, h


def test_late_answer_and_old_numbers_never_show(browser, base):
    """Быстрый переход между одноимёнными магазинами: цифры первого исчезают сразу, опоздавший ответ не рисуется."""
    with Tab(browser, base) as t:
        p = t.go("#/?days=14", "#sumTotal")

        def slow(route):
            if "shop=1" in route.request.url:
                time.sleep(1.2)
            route.continue_()
        p.route("**/api/home?*", slow)
        p.evaluate("location.hash = '#/?days=14&shop=1'")
        p.wait_for_timeout(60)
        assert p.locator("#sumTotal").count() == 0  # прежняя сумма убрана до ответа
        p.evaluate("location.hash = '#/?days=14&shop=2'")
        p.wait_for_selector("#sumTotal")
        assert text(p, "#sumTotal") == "369 000 ₽"
        p.wait_for_timeout(1600)
        assert text(p, "#sumTotal") == "369 000 ₽"


def test_failure_state_and_safe_retry(browser, base):
    with Tab(browser, base, (375, 667)) as t:
        p = t.go("#/?days=14", "#sumTotal")
        fail = {"on": True}
        p.route("**/api/home?*", lambda r: r.fulfill(status=500, json={"detail": "сбой"}) if fail["on"] else r.continue_())
        p.evaluate("location.hash = '#/?days=30'")
        p.wait_for_selector("[data-action=retry]")
        assert "Не удалось загрузить" in p.inner_text("#view") and "₽" not in p.inner_text("#view")
        fail["on"] = False
        p.click("[data-action=retry]")
        p.wait_for_selector("#sumTotal")
        # нет доступа к магазину
        p.evaluate("location.hash = '#/shop/3/sales'")
        p.wait_for_selector("text=Здесь ничего нет")


def test_manager_sees_no_money_sections(browser, base):
    with Tab(browser, base, user="manager") as t:
        p = t.go("#/?days=14", "#sumTotal")
        p.evaluate("document.querySelectorAll('#view details').forEach(d => d.open = true)")
        assert "Прибыль" not in p.inner_text("#view") and "Добавить магазин" not in p.inner_text("#view") and "Взять на проверку" not in p.inner_text("#view")
        for h in ("#/shop/1/finance", "#/shop/1/settings", "#/shops/add"):
            t.go(h)
            assert "открыт только руководителю" in p.inner_text("#view"), h


def test_empty_cabinet_and_connection_wizard(browser, base):
    with Tab(browser, base, (375, 667), user="empty") as t:
        p = t.go("#/")
        assert "Магазинов пока нет" in p.inner_text("#view")
        p.click("text=Добавить магазин")
        p.wait_for_selector(".choice")
        p.click(".choice [data-p=wb]")
        assert "запрещает передавать сторонним сервисам" in p.inner_text("#view")  # чужой сервер: персональный токен не просим
        p.click("[data-action=where]")
        assert p.locator(".where:not(.hidden) li").count() == 4 and p.locator(".where:not(.hidden) a[href^='https://dev.wildberries.ru']").count() == 1
        p.click(".choice [data-p=ozon]")
        assert p.evaluate("document.querySelector('#perfFold').open") is False
        p.click("[data-submit]")
        assert "только цифры" in p.inner_text("#oclientErr") and p.evaluate("document.activeElement.id") == "oclient"
        p.fill("#oclient", "1000009")
        p.fill("#okey", "synthetic-key-000000")
        p.click("#perfFold > summary")
        p.fill("#operfid", "cid")
        p.click("[data-submit]")
        assert "Client Secret" in p.inner_text("#opersecErr")
        assert t.overflow() <= 0
        p.fill("#operfid", "")
        posts = []
        p.route("**/api/sellers/ozon", lambda r: (posts.append(r.request.post_data_json), r.fulfill(json={"id": 77, "name": "Проба", "check": {"performance_error": None}, "connection": {
            "scopes": {"seller": True, "performance": "none"}, "status": {"issues": [], "level": "loading", "text": ""}}})))
        p.click("[data-submit]")
        p.wait_for_selector(".steps2")
        body = p.inner_text("#view")
        assert "Доступ проверен" in body and "Первые данные загружаются" in body and "последние две недели" in body and posts[0]["api_key"] == "synthetic-key-000000"
        assert "synthetic-key" not in p.content() and "synthetic-key" not in p.evaluate("JSON.stringify(localStorage) + location.href")


def test_hypothesis_flow_changes_nothing_outside(browser, base):
    with Tab(browser, base) as t:
        p = t.go("#/?days=14", "#sumTotal")
        sent = []
        p.on("request", lambda r: sent.append((r.method, r.url.split("/api")[-1])) if r.method != "GET" else None)
        p.click(".hyp summary")
        assert all(w in p.inner_text(".hyp") for w in ("Что изменить", "Риск", "Как проверить", "Когда остановить"))
        assert sent == []
        p.click("text=Взять на проверку")
        p.wait_for_selector(".hyp .chip.warn")
        assert sent == [("POST", "/sellers/1/hypotheses")]
        p.click(".hyp summary")
        assert p.locator("[data-do=confirmed]").is_disabled() and "Нужно не меньше 7 полных дней" in p.inner_text(".hyp")
        assert "Гипотеза взята на проверку" in p.inner_text("#journal")


def test_keyboard_and_chart(browser, base):
    with Tab(browser, base) as t:
        p = t.go("#/?days=14", "#sumTotal")
        p.keyboard.press("Tab")
        assert p.evaluate("document.activeElement.className") == "skip"
        p.focus("#area")
        p.keyboard.press("End")
        p.keyboard.press("ArrowLeft")
        assert "26 декабря" in text(p, "#areaSay") or "₽" in text(p, "#areaSay")
        assert p.locator("#area .tip.on").count() == 1
        p.keyboard.press("Escape")
        assert p.locator("#area .tip.on").count() == 0
        assert p.locator("#areaFold table tr").count() == 15
        ring = p.evaluate("(() => { const b = document.querySelector('.plat button'); b.focus(); return getComputedStyle(b).outlineStyle; })()")
        assert ring != "none"


def test_reduced_motion_and_no_fake_activity(browser, base):
    with Tab(browser, base, reduced_motion="reduce") as t:
        p = t.go("#/", "#sumTotal")
        assert p.evaluate("getComputedStyle(document.querySelector('#side')).transitionDuration") in ("0s", "")
        assert p.evaluate("document.body.classList.contains('crew-on')") is False


@pytest.mark.parametrize("size", [(375, 667), (768, 1024)])
def test_tens_of_millions_and_long_names(browser, big, size):
    with Tab(browser, big, size) as t:
        r = t.ctx.request.patch(big + "api/sellers/1", headers={"Authorization": "Bearer " + t.token},
                                data={"name": "Очень длинное название магазина подарков, свечей и упаковки для проверки переноса строк"})
        assert r.ok
        p = t.go("#/?days=90", "#sumTotal")
        assert len(text(p, "#sumTotal")) >= 13 and t.overflow() <= 0
        b, card = p.locator("#sumTotal").bounding_box(), p.locator(".sum-card").bounding_box()
        assert p.evaluate("(() => { const e = document.querySelector('#sumTotal'); return e.scrollWidth <= e.clientWidth; })()") and b["x"] >= card["x"]
        p.evaluate("document.querySelectorAll('#view details').forEach(d => d.open = true)")
        assert t.overflow() <= 0


@pytest.fixture(scope="module")
def ozon(tmp_path_factory):
    p, url = _serve(tmp_path_factory.mktemp("ozon"), "ozon")
    yield url
    p.kill()


@pytest.mark.parametrize("size", [(375, 667), (1440, 900)])
def test_ozon_shop_after_loading(browser, ozon, size):
    """Заказы Ozon видны, а то, чего сервис не загружает, — словами, не нулями; ссылок и подписей WB в магазине нет."""
    shots = os.environ.get("SHOTS")
    with Tab(browser, ozon, size) as t:
        p = t.go("#/?days=14", "#sumTotal")
        card = p.locator("details.shop[data-shop='2']")
        if card.get_attribute("open") is None:
            card.locator("summary").click()
        text = card.inner_text()
        assert "369" in text and "Пока не загружается" in text and "без цены" not in text and t.overflow() <= 0  # себестоимость указана
        if shots:
            card.screenshot(path=f"{shots}/home-{size[0]}.png")
        for hash_, words in (("#/shop/2?days=14", ("выкупы Ozon сервис не загружает", "на Ozon", "Ozon отдаёт остатки без цены", "На Ozon")),
                             ("#/shop/2/sales", ("SKU Ozon", "Выкупы, возвраты и рекламу Ozon")), ("#/shop/2/product/201", ("открыть на Ozon",))):
            p = t.go(hash_)
            p.wait_for_function("w => document.querySelector('#view').innerText.toLowerCase().includes(w.toLowerCase())", arg=words[0])
            body = p.inner_text("#view")
            assert all(w.lower() in body.lower() for w in words), (hash_, words)
            assert p.locator("#view a[href*='wildberries.ru']").count() == 0 and "финотчёту WB" not in body and "Штрафы\n0" not in body and "Реклама за окно, ₽\n0" not in body
            assert t.overflow() <= 0, hash_
            if shots:
                p.screenshot(path=f"{shots}/{hash_.strip('#/').replace('/', '-').split('?')[0]}-{size[0]}.png", full_page=True)


@pytest.mark.parametrize("size", [(390, 844), (1440, 900)])
def test_labels_page(browser, base, size):
    """Этикетки (agents-hq#316): ввод, ошибка по строке, предпросмотр, PDF, партия и QR."""
    with Tab(browser, base, size=size, accept_downloads=True) as t:
        p = t.go()
        assert p.locator('#side a[href="/labels"]').count() == 1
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
