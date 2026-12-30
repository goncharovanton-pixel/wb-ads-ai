"""Правила для сборщиков и запрет по умолчанию для всего, что не объявлено публичным. Только синтетика."""
import os
import subprocess
import sys
import textwrap

SCRIPT = textwrap.dedent(r'''
    import asyncio, re
    from urllib.robotparser import RobotFileParser
    from fastapi.testclient import TestClient
    import app.main as m
    from app import db
    from app.models import Base

    async def init():
        async with db.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
    asyncio.run(init())

    # всё, что отвечает без входа; новый открытый метод добавляется сюда осознанно
    PUBLIC = {("get", "/"), ("get", "/compare"), ("get", "/labels"), ("get", "/labels/scan"), ("get", "/terms"), ("get", "/robots.txt"), ("get", "/static/{name}"),
              ("get", "/api/health"), ("post", "/api/login"),
              ("get", "/api/join/{code}"), ("post", "/api/join")}   # по одноразовому приглашению
    c = TestClient(m.app)  # без with: фоновые циклы не запускаются
    routes = [(method, path) for path, ops in m.app.openapi()["paths"].items() for method in ops]
    closed = [r for r in routes if r not in PUBLIC]
    assert len(closed) > 80, len(closed)
    for method, path in closed:
        url = re.sub(r"\{[^}]+\}", "1", path)
        for headers in ({}, {"Authorization": "Bearer forged"}):
            r = c.request(method, url, headers=headers, json={})
            assert r.status_code == 401, (method, path, r.status_code, r.text[:200])
    for url in ("/docs", "/redoc", "/openapi.json", "/static/terms.html", "/static/index.html"):
        assert c.get(url).status_code == 404, url
    r = c.get("/terms")
    assert r.status_code == 200 and "обучения моделей" in r.text

    rules = RobotFileParser()
    rules.parse(c.get("/robots.txt").text.splitlines())
    for bot in m.AI_TRAINING_BOTS:
        assert not rules.can_fetch(bot, "/") and not rules.can_fetch(bot, "/compare"), bot
    for bot in ("Googlebot", "YandexBot", "OAI-SearchBot", "ChatGPT-User", "Claude-SearchBot", "Claude-User", "TelegramBot"):
        assert rules.can_fetch(bot, "/") and rules.can_fetch(bot, "/compare") and not rules.can_fetch(bot, "/api/sellers"), bot
    print("OK")
''')


def test_closed_by_default_and_crawler_rules(tmp_path):
    from cryptography.fernet import Fernet
    env = {**os.environ, "DATABASE_URL": f"sqlite+aiosqlite:///{tmp_path}/t.db", "ADMIN_TOKEN": "secret-admin-token",
           "SECRET_KEY": Fernet.generate_key().decode(), "DRY_RUN": "true"}
    r = subprocess.run([sys.executable, "-c", SCRIPT], env=env, capture_output=True, text=True, timeout=180,
                       cwd=os.path.dirname(os.path.dirname(__file__)))
    assert r.returncode == 0 and "OK" in r.stdout, r.stderr[-2000:]
