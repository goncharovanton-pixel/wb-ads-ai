"""Стенд автовыпуска (agents-hq#408): настоящие Docker + compose + git + SSH-подпись + SQLite; приложение и CI
синтетические. Вручную, не в pytest и не на боевом сервере: python tests/docker_e2e_release.py
Нужны Docker, ssh-keygen и образ python:3.12-slim. Создаёт и убирает свой compose-проект wbe2e-app."""
import importlib.util, json, os, shutil, sqlite3, subprocess, sys, tempfile, time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("wb_release", ROOT / "deploy" / "release.py")
rel = importlib.util.module_from_spec(spec); spec.loader.exec_module(rel)

def sh(cwd, *a):
    r = subprocess.run(a, cwd=cwd, capture_output=True, text=True)
    if r.returncode:
        raise SystemExit(f"{a}: {r.stderr[-800:]}")
    return r.stdout.strip()

tmp = Path(tempfile.mkdtemp(prefix="wbe2e"))
origin, app, etc, state = tmp / "origin", tmp / "wbe2e-app", tmp / "etc", tmp / "state"
for d in (origin / "app", origin / "deploy", app, etc):
    d.mkdir(parents=True, exist_ok=True)
files = {
    "Dockerfile": "FROM python:3.12-slim\nWORKDIR /srv\nCOPY app ./app\nCMD [\"python\", \"-m\", \"app.server\"]\n",
    "app/__init__.py": "",
    "app/config.py": "import os\nclass S: dry_run = os.getenv('DRY_RUN', 'true').lower() == 'true'\nsettings = S()\n",
    "app/main.py": ("import contextlib\n"
        "class C:\n    async def run_sync(self, f, *a): pass\n"
        "class E:\n    @contextlib.asynccontextmanager\n    async def begin(self): yield C()\n    async def dispose(self): pass\n"
        "engine = E()\nclass Base:\n    class metadata: create_all = None\n"
        "_ensure_columns = None\nasync def _migrate_costs(): pass\n"),
    "app/server.py": ("from http.server import BaseHTTPRequestHandler, HTTPServer\nfrom pathlib import Path\n"
        "BAD = Path('app/bad').exists()\n"
        "class H(BaseHTTPRequestHandler):\n    def do_GET(self):\n        self.send_response(500 if BAD else 200); self.end_headers()\n"
        "HTTPServer(('127.0.0.1', 8000), H).serve_forever()\n"),
}
for n, t in files.items():
    (origin / n).write_text(t)
shutil.copy(ROOT / "docker-compose.yml", origin / "docker-compose.yml")
shutil.copy(ROOT / "deploy" / "Caddyfile", origin / "deploy" / "Caddyfile")
shutil.copytree(ROOT / "deploy" / "tunnel", origin / "deploy" / "tunnel")
os.environ.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
sh(origin, "git", "init", "-q", "-b", "main"); sh(origin, "git", "config", "user.email", "t@example.invalid")
sh(origin, "git", "config", "user.name", "t")
def commit(msg):
    sh(origin, "git", "add", "-A"); sh(origin, "git", "commit", "-qm", msg)
    return sh(origin, "git", "rev-parse", "HEAD")
v1 = commit("v1")
sh(tmp, "cp", "-r", str(origin) + "/.", str(app)); shutil.rmtree(app / ".git")
(app / ".env").write_text("DRY_RUN=false\nRELEASE_DRY_RUN=false\n")
(app / "data").mkdir(); c = sqlite3.connect(app / "data" / "wbads.db"); c.execute("create table t(v)"); c.commit(); c.close()
sh(tmp, "ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(tmp / "owner"))
pub = (tmp / "owner.pub").read_text().split()
(etc / "allowed_signers").write_text(f'owner namespaces="git" {pub[0]} {pub[1]}\n')

def compose(*a):
    return sh(app, "docker", "compose", "--project-directory", str(app), "-f", str(app / "docker-compose.yml"), *a)
def container():
    cid = compose("ps", "--status", "running", "-q", "app")
    return sh(app, "docker", "inspect", "-f", "{{.Id}}|{{.Image}}", cid).split("|") if cid else [None, None]
def env_dry():
    return sh(app, "docker", "exec", container()[0], "python", "-c", "import os;print(os.environ['DRY_RUN'])")
def approve(seq, sha):
    msg = f"project: wb-ads-ai\nsha: {sha}\nreview: http://example.invalid/r\nexpires: 9999999999"
    sh(origin, "git", "-c", "gpg.format=ssh", "-c", f"user.signingkey={tmp/'owner'}", "tag", "-s",
       f"wb-release/{seq}", sha, "-m", msg)
def release():
    state.mkdir(exist_ok=True)
    docker = rel.Docker(app, state)
    cfg = {"app": str(app), "state": str(state), "url": str(origin), "image": docker.default_image()}
    return rel.Release(cfg, etc, docker=docker, ci=lambda *a: None, sleep=lambda s: __import__("time").sleep(1))
def override():
    p = state / "override.yml"
    return p.read_text() if p.exists() else None
def ok(cond, label):
    print(("PASS " if cond else "FAIL ") + label)
    if not cond: ok.failed = True
ok.failed = False

try:
    compose("up", "-d", "--build", "--no-deps", "app")
    ok(env_dry() == "false", "исходный контейнер: DRY_RUN=false")

    (origin / "app" / "v").write_text("2"); v2 = commit("v2"); approve(1, v2)
    # версия выложена вручную, без метки: выпуск стоит до проверенной инициализации
    code = release().run()
    ok(code == "unknown_version" and override() is None, f"недоказанная версия ({code}): отказ")
    code = release().init(v1)
    ok(code == "unsafe_dry_run", f"init при DRY_RUN=false отказывает ({code})")
    (app / ".env").write_text("DRY_RUN=false\nRELEASE_DRY_RUN=true\n")
    compose("up", "-d", "--no-deps", "--no-build", "app"); time.sleep(3)
    code = release().init(v2)
    ok(code == "wrong_sha", f"init с чужим SHA отказывает ({code})")
    code = release().init(v1)
    ok(code == "ok" and release().docker.current()[1] == "", f"init сверил код в контейнере с v1 ({code})")
    (app / ".env").write_text("DRY_RUN=false\nRELEASE_DRY_RUN=false\n")
    r = release(); before = (container(), override())
    real, n = r.backup, []
    def backup(seq):
        n.append(1)
        if len(n) == 2: raise rel.Refuse("backup")
        return real(seq)
    r.backup = backup
    code = r.run()
    ok(code == "backup" and (container(), override()) == before, f"сбой второй копии ({code}): контейнер и конфигурация прежние")
    code = release().run()
    ok(code == "ok" and release().docker.current()[1] == v2, f"выпуск v2 ({code})")
    ok(env_dry() == "true", "override перекрывает RELEASE_DRY_RUN=false")
    ok(not (state / "candidate.yml").exists(), "временный override удалён")
    new = container()[1]
    compose("up", "-d", "--no-deps", "--no-build", "app")
    ok(container()[1] == new, "обычный compose up оставляет новый образ")
    # вернуть запущенный из override контейнер, чтобы следующий выпуск видел его
    release().docker.up()

    (origin / "app" / "bad").write_text("x"); v3 = commit("v3"); approve(2, v3)
    code = release().run()
    ok(code == "health" and container()[1] == new, f"плохой кандидат ({code}): откат на v2")
    ok(env_dry() == "true", "после отката DRY_RUN=true")
    compose("up", "-d", "--no-deps", "--no-build", "app")
    ok(container()[1] == new, "после отката обычный compose up поднимает прежний образ")
    release().docker.up()

    (origin / "app" / "bad").unlink(); v4 = commit("v4"); approve(3, v4)
    r = release(); before = (container(), override())
    def use(image): raise KeyboardInterrupt
    r.docker.use = use
    try:
        r.run()
    except KeyboardInterrupt:
        pass
    ok((container(), override()) == before and r.load()["blocker"] == "interrupted", "прерывание на границе: всё прежнее, interrupted")
    ok(release().run() == "interrupted", "следующий cron стоит")
    compose("stop", "app")
    code = release().ack()
    ok(code == "no_app" and release().load()["blocker"] == "interrupted", f"ack без приложения ({code}): стоп остаётся")
    release().docker.up(); time.sleep(3)
    code = release().ack()
    ok(code == "ok" and release().run() == "idle", f"после ack ({code}) разрешение израсходовано")
finally:
    subprocess.run(["docker", "compose", "--project-directory", str(app), "-f", str(app / "docker-compose.yml"), "down", "-t", "1"], capture_output=True)
    ids = subprocess.run(["docker", "images", "-q", "wbe2e-app-app"], capture_output=True, text=True).stdout.split()
    if ids: subprocess.run(["docker", "rmi", "-f", *ids], capture_output=True)
    shutil.rmtree(tmp)
sys.exit(1 if ok.failed else 0)
