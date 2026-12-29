"""Ответ Ozon подтверждает ключ, только если он в ожидаемой форме: страница прокси, {} или битый JSON — это
«не проверено», а не «0 кампаний». Настоящие call/_token, вместо сети — заглушка транспорта httpx."""
import asyncio

import httpx
import pytest

from app import ozon_client
from test_home import scenario

CALL = {"perf": ozon_client.PerfAPI.call, "seller": ozon_client.SellerAPI.call}
TOKEN = httpx.Response(200, json={"access_token": "t", "expires_in": 1800})


def stub(monkeypatch, token, answer):
    class Fake:
        def __init__(self, *a, **k): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def post(self, url, json=None): return token
        async def request(self, method, url, **k): return answer
    async def nosleep(sec): pass
    monkeypatch.setattr(ozon_client.httpx, "AsyncClient", Fake)
    monkeypatch.setattr(ozon_client.asyncio, "sleep", nosleep)
    monkeypatch.setattr(ozon_client.PerfAPI, "call", CALL["perf"])
    monkeypatch.setattr(ozon_client.SellerAPI, "call", CALL["seller"])
    monkeypatch.setattr(ozon_client.PerfAPI, "_tokens", {})


def html(code=200):
    return httpx.Response(code, content=b"<html>temporary proxy page</html>", headers={"content-type": "text/html"})


def raw(body):
    return httpx.Response(200, content=body, headers={"content-type": "application/json"})


UNKNOWN = [html(), html(302), html(404), html(429), html(500), html(503), raw(b"{bad"), raw(b""), raw(b"[]"), raw(b"{}"),
           raw(b'{"list": "oops"}'), raw(b'{"list": null}'), raw(b'{"list": [null]}'), raw(b'{"list": [{}]}'),
           raw(b'{"list": [{"id": ""}]}'), raw(b'{"list": [{"id": "1"}, {"title": "x"}]}'), httpx.Response(204)]


@pytest.mark.parametrize("answer", UNKNOWN)
def test_perf_unknown_answer_is_not_a_check(monkeypatch, answer):
    stub(monkeypatch, TOKEN, answer)
    with pytest.raises(ozon_client.OzonNetworkError):
        asyncio.run(ozon_client.PerfAPI("a", "s").check())


@pytest.mark.parametrize("body, n", [(b'{"list": []}', 0), (b'{"list": [], "total": "0"}', 0), (b'{"list": [{"id": "7"}]}', 1)])
def test_perf_correct_list_is_accepted(monkeypatch, body, n):
    stub(monkeypatch, TOKEN, raw(body))
    assert asyncio.run(ozon_client.PerfAPI("a", "s").check()) == {"campaigns": n}


@pytest.mark.parametrize("code", [401, 403])
def test_perf_refusal_stays_a_refusal(monkeypatch, code):
    stub(monkeypatch, TOKEN, html(code))
    with pytest.raises(ozon_client.OzonError) as e:
        asyncio.run(ozon_client.PerfAPI("a", "s").check())
    assert not isinstance(e.value, ozon_client.OzonNetworkError)


@pytest.mark.parametrize("body", [b'{"access_token": null}', b'{"access_token": ""}', b'{"access_token": "  "}',
                                  b'{"access_token": 5}', b'{"access_token": {}}', b"{}", b"[]", b'"x"', b"{bad",
                                  b'{"access_token": "t", "expires_in": "soon"}'])
def test_bad_token_is_not_cached(monkeypatch, body):
    stub(monkeypatch, raw(body), raw(b'{"list": []}'))
    with pytest.raises(ozon_client.OzonNetworkError):
        asyncio.run(ozon_client.PerfAPI("a", "s")._token())
    assert not ozon_client.PerfAPI._tokens


SELLER_UNKNOWN = [html(), html(429), html(500), raw(b"{bad"), raw(b""), raw(b"[]"), raw(b"{}"), raw(b'{"result": null}'),
                  raw(b'{"result": {}}'), raw(b'{"result": {"items": "oops"}}'), httpx.Response(302)]


@pytest.mark.parametrize("answer", SELLER_UNKNOWN)
def test_seller_unknown_answer_is_not_a_check(monkeypatch, answer):
    stub(monkeypatch, TOKEN, answer)
    with pytest.raises(ozon_client.OzonNetworkError):
        asyncio.run(ozon_client.SellerAPI("1", "k").check())


def test_unknown_answer_keeps_stored_keys_and_history(tmp_path):
    scenario(tmp_path, r'''
        import importlib.util, httpx
        from app.crypto import decrypt
        # настоящие call (block_network их закрыл), транспорт — заглушка
        spec = importlib.util.find_spec("app.ozon_client"); real = importlib.util.module_from_spec(spec); spec.loader.exec_module(real)
        real.OzonError, real.OzonNetworkError = ozon_client.OzonError, ozon_client.OzonNetworkError
        ozon_client.PerfAPI.call, ozon_client.SellerAPI.call = real.PerfAPI.call, real.SellerAPI.call
        ANSWER, SENT = {}, []
        class Fake:
            def __init__(self, *a, **k): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *a): return False
            async def post(self, url, json=None):
                SENT.append(("POST", url)); return httpx.Response(200, json={"access_token": "t"})
            async def request(self, method, url, **k):
                SENT.append((method, url)); return ANSWER["r"]
        ozon_client.httpx.AsyncClient = Fake
        async def later(sid): pass
        runner.run_seller = later
        async def state(s):
            x = await s.get(Seller, 2)
            rows = await s.scalar(select(func.count()).select_from(SaleDay).where(SaleDay.seller_id == 2))
            return x.perf_enc, x.token_enc, x.scopes, rows
        ANSWER["r"] = httpx.Response(200, json={"list": []})
        perf = {"client_id": "acc-a", "client_secret": "secret-a"}
        assert c.put("/api/sellers/2/performance", headers=O, json=perf).status_code == 200
        before = do(state)
        for bad in (httpx.Response(200, content=b"<html>", headers={"content-type": "text/html"}), httpx.Response(200, json={}),
                    httpx.Response(200, content=b"{bad", headers={"content-type": "application/json"}), httpx.Response(500, text="x")):
            ANSWER["r"] = bad
            r = c.put("/api/sellers/2/performance", headers=O, json={"client_id": "acc-b", "client_secret": "secret-b"})
            assert r.status_code == 502 and "не сохранён" in r.text, r.text
            r = c.put("/api/sellers/2/ozon-key", headers=O, json={"api_key": "n" * 30})
            assert r.status_code == 502 and "не сохранён" in r.text, r.text
            r = c.post("/api/sellers/ozon", headers=E, json={"client_id": "42", "api_key": "k" * 30})
            assert r.status_code == 502, r.text
            assert do(state) == before
        assert {u.split(".ru")[1] for _, u in SENT} <= {"/api/client/token", "/api/client/campaign", "/v3/product/list"}
    ''')
