"""Сценарий в отдельном процессе со своей базой и закрытой сетью."""
import os
import subprocess
import sys
import textwrap

ROOT = os.path.dirname(os.path.dirname(__file__))
HEAD = textwrap.dedent(r'''
    import asyncio, json, sys
    sys.path.insert(0, "tests")
    import synthetic as syn
    from fastapi.testclient import TestClient
    syn.block_network()
    asyncio.run(syn.seed())
    import app.main as m
    c = TestClient(m.app)
    def login(l): return {"Authorization": "Bearer " + c.post("/api/login", json={"login": l, "password": l + "-pass-1"}).json()["token"]}
    O, M, S2 = (login(x) for x in ("owner", "manager", "second"))
    def get(url, h=O, code=200):
        r = c.get(url, headers=h); assert r.status_code == code, (url, r.status_code, r.text[:300]); return r.json()
''')


def scenario(tmp_path, body):
    from cryptography.fernet import Fernet
    env = {**os.environ, "DATABASE_URL": f"sqlite+aiosqlite:///{tmp_path}/t.db", "ADMIN_TOKEN": "secret-admin-token",
           "SECRET_KEY": Fernet.generate_key().decode(), "DRY_RUN": "true"}
    r = subprocess.run([sys.executable, "-c", HEAD + textwrap.dedent(body) + "\nprint('OK')"], env=env, capture_output=True, text=True, timeout=180, cwd=ROOT)
    assert r.returncode == 0 and "OK" in r.stdout, r.stderr[-3000:]
