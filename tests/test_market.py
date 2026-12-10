"""Снимок выдачи WB из браузера: очистка, цена, пересчёт на штуку."""
from app import market


def test_clean_items_and_prices():
    items = market.clean_items([{"nm": "123456789", "text": "Коробка 7х7х6  200 шт\n1 380 ₽ 3 990 ₽"},
                                {"nm": 123456789, "text": "повтор"}, {"nm": "abc"}, {"nm": 12}, "мусор",
                                {"nm": 987654321, "text": "x" * 2000}])
    assert [i["nm"] for i in items] == [123456789, 987654321] and len(items[1]["text"]) == market.MAX_TEXT
    assert market.site_price(items[0]["text"]) == 1380
    assert market.site_price("Цена 899 ₽") == 899 and market.site_price("1 249,50 ₽") == 1249
    assert market.site_price("нет цены") is None and market.site_price("5 ₽") is None


def test_unit_price_and_urls():
    assert market.equivalent(700, 100, 200) == 1400 and market.equivalent(700, None, 200) == 700
    assert market.per_unit(1400, 200) == 7
    u = market.search_url("коробка самосборная 7х7х6")
    assert market.query_from_url(u) == "коробка самосборная 7х7х6"
    assert market.WB_ORIGIN.match("https://www.wildberries.ru") and not market.WB_ORIGIN.match("https://wildberries.ru.evil.com")


def test_long_429_does_not_sleep(monkeypatch, tmp_path):
    """Долгий запрет WB (X-Ratelimit-Retry > минуты) — ошибка сразу, повторный вызов не идёт в сеть."""
    import asyncio, httpx, pytest
    from app import wb_client
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(429, headers={"X-Ratelimit-Retry": "1409"})
    real = httpx.AsyncClient
    monkeypatch.setattr(wb_client.httpx, "AsyncClient", lambda *a, **kw: real(transport=httpx.MockTransport(handler),
                                                                               base_url=kw.get("base_url", "")))
    monkeypatch.setattr(wb_client, "_store_path", lambda: str(tmp_path / "wb_limits.json"))
    monkeypatch.setattr(wb_client, "_penalty", {})
    c = wb_client.WBClient("x" * 40, 999)
    with pytest.raises(wb_client.WBError, match="1409"):
        asyncio.run(c._call("balance"))
    with pytest.raises(wb_client.WBError, match="ещё на"):
        asyncio.run(c._call("balance"))
    assert len(calls) == 1
    # запрет пережил «перезапуск»: загружается из файла
    wb_client._penalty.clear()
    wb_client._load_blocks()
    assert wb_client.block_left("x" * 40, "balance") > 1000


def test_adverts_window_survives_restart(monkeypatch, tmp_path):
    """Список кампаний: после удачного запроса следующий — не раньше часа, без сети и после «перезапуска»;
    429 запоминает, сколько WB просил ждать; «осталось 0» без Reset — ждём выученное окно."""
    import asyncio, httpx, pytest
    from app import wb_client
    calls, answer = [], {"code": 200, "headers": {}}

    def handler(request):
        calls.append(str(request.url))
        return httpx.Response(answer["code"], headers=answer["headers"], json={"adverts": []})
    real = httpx.AsyncClient
    monkeypatch.setattr(wb_client.httpx, "AsyncClient", lambda *a, **kw: real(transport=httpx.MockTransport(handler),
                                                                               base_url=kw.get("base_url", "")))
    monkeypatch.setattr(wb_client, "_store_path", lambda: str(tmp_path / "wb_limits.json"))
    for name in ("_penalty", "_planned", "_learned"):
        monkeypatch.setattr(wb_client, name, {})

    async def no_wait(self, group, interval):
        return None
    monkeypatch.setattr(wb_client._Limiter, "wait", no_wait)
    tok = "y" * 40
    c = wb_client.WBClient(tok, 998)
    assert asyncio.run(c.adverts(list(range(1, 80)))) == [] and "ids=1%2C" in calls[0] and calls[0].count("%2C") == 49
    with pytest.raises(wb_client.WBWait):
        asyncio.run(c.adverts([1]))
    assert len(calls) == 1 and wb_client.wait_left(tok, "adverts") > 3500
    wb_client._planned.clear(); wb_client._load_blocks()
    assert wb_client.wait_left(tok, "adverts") > 3500                       # пережило перезапуск
    # 429 на другом методе: окно выучено; потом «осталось 0» без Reset — ждём его, а не стучимся
    answer.update(code=429, headers={"X-Ratelimit-Retry": "7200", "X-Ratelimit-Reset": "7200", "X-Ratelimit-Limit": "1"})
    with pytest.raises(wb_client.WBError, match="7200"):
        asyncio.run(c._call("news"))
    wb_client._penalty.clear()
    answer.update(code=200, headers={"X-Ratelimit-Remaining": "0", "X-Ratelimit-Limit": "1"})
    asyncio.run(c._call("news"))
    with pytest.raises(wb_client.WBWait):
        asyncio.run(c._call("news"))
    assert wb_client.wait_left(tok, "news") > 7000


def test_advert_batch_order():
    from app.runner import advert_batch
    st = {1: 11, 2: 9, 3: 11, 4: 9, 5: 11, 6: 9}
    assert advert_batch(st, {1, 2, 3, 4, 5}, size=4) == [6, 2, 4, 1]          # новая, активные, пауза
    assert advert_batch(st, {1, 2, 3, 4, 5}, size=4, turn=1) == [6, 2, 4, 3]  # пауза по кругу
