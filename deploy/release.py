#!/usr/bin/env python3
"""Автовыпуск WB Ads: сервер сам забирает ровно тот SHA, который владелец разрешил подписанным тегом.

Команды (на сервере, под root): install | dry-run | status | run | disable | ack
Подробно — docs/auto-release.md. Только стандартная библиотека.

Правило одно: всё, что не доказано (подпись, происхождение из main, CI, копия базы, DRY_RUN, версия в
контейнере), считается отказом. Секреты и .env не читаются и не печатаются; наружу — только коды и SHA.
"""
import argparse
import fcntl
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

PROJECT = "wb-ads-ai"
SLUG = "goncharovanton-pixel/wb-ads-ai"
WORKFLOW = ".github/workflows/tests.yml"
TAG_PREFIX = "wb-release/"
# Эти файлы на сервере должны совпадать с кандидатом: права, порты и тома автовыпуск не меняет.
INFRA = ("docker-compose.yml", "deploy/Caddyfile", "deploy/tunnel/Dockerfile", "deploy/tunnel/entrypoint.sh")
MIN_FREE_MB = 2048
BACKUPS_KEEP = 5
SHA_RE = re.compile(r"^[0-9a-f]{40}$")

# Репетиция миграции: тот же порядок, что в lifespan, но на копии базы и без сети.
MIGRATE = """
import asyncio
from app import main
async def go():
    async with main.engine.begin() as conn:
        await conn.run_sync(main.Base.metadata.create_all)
        await conn.run_sync(main._ensure_columns)
    await main._migrate_costs()
    await main.engine.dispose()
asyncio.run(go())
"""

BLOCKERS = {
    "fetch": "GitHub недоступен (git)",
    "approval": "подписанное разрешение не прошло проверку",
    "expired": "срок разрешения истёк",
    "not_in_main": "SHA не из main",
    "downgrade": "SHA старее уже выпущенного",
    "ci_unknown": "статус CI получить нельзя",
    "ci_failed": "обязательный CI не зелёный для этого дерева",
    "disk": "мало места",
    "config": "нет .env, базы или работающего контейнера",
    "infra_differs": "compose/Caddy/туннель на сервере отличаются от кандидата — нужна ручная выкладка",
    "manual_change": "версия на сервере менялась мимо автовыпуска — проверьте и выполните ack",
    "build": "образ не собрался",
    "migration": "миграция на копии базы не прошла",
    "backup": "нет проверенной копии базы",
    "dry_run": "нельзя гарантировать DRY_RUN=true",
    "revoked": "разрешение отозвано или изменилось во время подготовки",
    "health": "кандидат не подтвердил версию или health",
    "rollback_failed": "откат не удался — нужна помощь, базу не восстанавливали",
    "interrupted": "выпуск прерван на переключении — проверьте сервер и выполните ack",
}
# Эти коды останавливают всё до ручного ack.
HALT = ("rollback_failed", "interrupted", "manual_change")


class Refuse(Exception):
    def __init__(self, code: str, final: bool = False):
        super().__init__(code)
        self.code, self.final = code, final  # final — это разрешение повторно не пробуем


def run(cmd, **kw) -> subprocess.CompletedProcess:
    kw.setdefault("capture_output", True)
    kw.setdefault("text", True)
    kw.setdefault("timeout", 1800)
    try:
        return subprocess.run(cmd, **kw)
    except (subprocess.TimeoutExpired, OSError):
        return subprocess.CompletedProcess(cmd, 124, "", "")


class Docker:
    """Всё обращение к Docker — здесь (в тестах подменяется целиком)."""

    def __init__(self, app: Path, state: Path):
        self.app, self.override = app, state / "override.yml"

    def _compose(self, *args):
        files = ["-f", str(self.app / "docker-compose.yml")]
        if self.override.exists():
            files += ["-f", str(self.override)]
        return run(["docker", "compose", "--project-directory", str(self.app), *files, *args])

    def current(self):
        """(id образа, метка SHA) работающего app или None."""
        cid = self._compose("ps", "--status", "running", "-q", "app").stdout.strip()
        if not cid:
            return None
        r = run(["docker", "inspect", "-f", '{{.Image}}|{{index .Config.Labels "wb.sha"}}', cid])
        if r.returncode:
            return None
        image, _, sha = r.stdout.strip().partition("|")
        return image, sha if SHA_RE.match(sha) else ""

    def default_image(self) -> str:
        r = run(["docker", "compose", "--project-directory", str(self.app),
                 "-f", str(self.app / "docker-compose.yml"), "config", "--images", "app"])
        names = r.stdout.split()
        return names[0] if r.returncode == 0 and len(names) == 1 else ""

    def build(self, src: Path, tag: str, sha: str) -> str:
        if run(["docker", "build", "-q", "--label", f"wb.sha={sha}", "-t", tag, str(src)]).returncode:
            return ""
        return run(["docker", "image", "inspect", "-f", "{{.Id}}", tag]).stdout.strip()

    def rehearse(self, image: str, data: Path) -> bool:
        return run(["docker", "run", "--rm", "--network", "none", "-e", "DRY_RUN=true",
                    "-e", "DATABASE_URL=sqlite+aiosqlite:////srv/data/wbads.db",
                    "-v", f"{data}:/srv/data", image, "python", "-c", MIGRATE]).returncode == 0

    def has_cap_migration(self, image: str) -> bool:
        return run(["docker", "run", "--rm", "--network", "none", image,
                    "test", "-f", "app/cap_migration.py"]).returncode == 0

    def use(self, image: str) -> None:
        """Переопределение поверх рабочего compose: точный образ и DRY_RUN=true, что бы ни стояло в .env."""
        self.override.write_text(
            f'services:\n  app:\n    image: "{image}"\n    environment:\n      DRY_RUN: "true"\n', encoding="utf-8")

    def dry_run_ok(self) -> bool:
        """До запуска приложения: что реально увидит код в этом образе с этим окружением."""
        r = self._compose("run", "--rm", "--no-deps", "-T", "app", "python", "-c",
                          "from app.config import settings; print(settings.dry_run)")
        return r.returncode == 0 and r.stdout.strip() == "True"

    def up(self) -> bool:
        return self._compose("up", "-d", "--no-deps", "--no-build", "app").returncode == 0

    def stop(self) -> bool:
        return self._compose("stop", "app").returncode == 0

    def healthy(self) -> bool:
        check = ("import urllib.request as u; from app.config import settings; "
                 "assert settings.dry_run; "
                 "assert u.urlopen('http://127.0.0.1:8000/api/health', timeout=8).status == 200")
        return self._compose("exec", "-T", "app", "python", "-c", check).returncode == 0

    def tag(self, image: str, name: str) -> bool:
        return run(["docker", "tag", image, name]).returncode == 0


def ci_green(cfg: dict, repo: Path, sha: str, opener=urllib.request.urlopen) -> None:
    """Зелёный обязательный workflow на самом SHA или на родителе слияния с тем же деревом."""
    token_file = Path(cfg.get("token_file") or "")
    if not cfg.get("token_file") or not token_file.is_file():
        raise Refuse("ci_unknown")
    token = token_file.read_text().strip()
    tree = git(repo, "rev-parse", f"{sha}^{{tree}}")
    candidates = [sha] + [p for p in git(repo, "rev-list", "--parents", "-n", "1", sha).split()[1:]
                          if git(repo, "rev-parse", f"{p}^{{tree}}") == tree]
    seen = []
    for c in candidates:
        req = urllib.request.Request(
            f"https://api.github.com/repos/{SLUG}/actions/runs?head_sha={c}&per_page=100",
            headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                     "User-Agent": "wb-release"})
        try:
            with opener(req, timeout=20) as resp:
                data = json.load(resp)
            seen += [r for r in data["workflow_runs"]
                     if r["path"] == WORKFLOW and r["head_sha"] == c
                     and r["event"] in ("pull_request", "push")
                     and r["head_repository"]["full_name"] == SLUG]
        except Exception:  # любая неясность — отказ; текст исключения может нести адрес и заголовки
            raise Refuse("ci_unknown") from None
    # Последний запуск по времени создания решает: старый зелёный не перекрывает новый красный.
    if not seen:
        raise Refuse("ci_unknown")
    if max(seen, key=lambda r: r["id"])["conclusion"] != "success":
        raise Refuse("ci_failed")


def git(repo: Path, *args, check: bool = True) -> str:
    r = run(["git", "--git-dir", str(repo), *args], timeout=600)
    if r.returncode and check:
        raise Refuse("fetch")
    return r.stdout.strip()


def fetch(repo: Path, url: str) -> None:
    if not repo.exists():
        if run(["git", "init", "-q", "--bare", str(repo)]).returncode:
            raise Refuse("fetch")
    git(repo, "fetch", "-q", "--no-tags", "--prune", url,
        "+refs/heads/main:refs/heads/main", f"+refs/tags/{TAG_PREFIX}*:refs/approvals/*")


def approvals(repo: Path) -> list:
    """[(номер, объект тега)] по убыванию номера."""
    out = []
    for line in git(repo, "for-each-ref", "--format=%(refname) %(objectname)", "refs/approvals").splitlines():
        ref, obj = line.split()
        n = ref.removeprefix("refs/approvals/")
        if re.fullmatch(r"[1-9][0-9]{0,8}", n):
            out.append((int(n), obj))
    return sorted(out, reverse=True)


def read_approval(repo: Path, signers: Path, seq: int, obj: str):
    """Поля разрешения, только если тег подписан ключом владельца и сам называет этот номер и этот SHA."""
    if git(repo, "cat-file", "-t", obj, check=False) != "tag":
        return None
    body = git(repo, "cat-file", "tag", obj)
    if "-----BEGIN SSH SIGNATURE-----" not in body:
        return None
    r = run(["git", "--git-dir", str(repo), "-c", "gpg.format=ssh", "-c", "gpg.ssh.program=ssh-keygen",
             "-c", f"gpg.ssh.allowedSignersFile={signers}", "verify-tag", obj])
    if r.returncode:
        return None
    signed = body.split("-----BEGIN SSH SIGNATURE-----")[0]
    head, _, message = signed.partition("\n\n")
    h = dict(x.split(" ", 1) for x in head.splitlines() if " " in x)
    f = dict(x.split(": ", 1) for x in message.splitlines() if ": " in x)
    sha = f.get("sha", "")
    if (h.get("tag") != f"{TAG_PREFIX}{seq}" or h.get("type") != "commit" or h.get("object") != sha
            or f.get("project") != PROJECT or not SHA_RE.match(sha)
            or not f.get("expires", "").isdigit() or not f.get("review", "").strip()):
        return None
    return {"seq": seq, "obj": obj, "sha": sha, "expires": int(f["expires"])}


def sqlite_copy(src: Path, dst: Path) -> bool:
    try:
        s = sqlite3.connect(f"file:{src}?mode=ro", uri=True)
        d = sqlite3.connect(dst)
        try:
            s.backup(d)
            ok = d.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        finally:
            d.close()
            s.close()
        os.chmod(dst, 0o600)
        return ok
    except (sqlite3.Error, OSError):
        return False


class Release:
    def __init__(self, cfg: dict, etc: Path, docker=None, ci=ci_green, sleep=time.sleep, clock=time.time):
        self.cfg, self.etc = cfg, etc
        self.app, self.state_dir = Path(cfg["app"]), Path(cfg["state"])
        self.repo = self.state_dir / "repo.git"
        self.db = self.app / "data" / "wbads.db"
        self.docker = docker or Docker(self.app, self.state_dir)
        self.ci, self.sleep, self.clock = ci, sleep, clock

    # --- состояние ---
    def load(self) -> dict:
        p = self.state_dir / "state.json"
        return json.loads(p.read_text()) if p.exists() else {}

    def save(self, st: dict) -> None:
        tmp = self.state_dir / "state.json.tmp"
        tmp.write_text(json.dumps(st, indent=1))
        os.replace(tmp, self.state_dir / "state.json")

    def status(self) -> dict:
        """Закрытый формат (agents-hq#363/#35): только коды, SHA и время."""
        st = self.load()
        cur = self.docker.current()
        return {"project": PROJECT,
                "approved_sha": st.get("approved_sha") or "unknown",
                "running_sha": (cur and cur[1]) or "unknown",
                "ci": st.get("ci", "unknown"),
                "checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.clock())),
                "health": "unknown" if not cur else ("ok" if self.docker.healthy() else "bad"),
                "last_attempt": st.get("last_attempt", "none"),
                "blocker": st.get("blocker", "none")}

    # --- выпуск ---
    def next_approval(self, st: dict):
        """Старший по номеру действительный тег новее обработанного. Неподписанные не мешают подписанным."""
        rejected = False
        for seq, obj in approvals(self.repo):
            if seq <= st.get("last_seq", 0):
                break
            a = read_approval(self.repo, self.etc / "allowed_signers", seq, obj)
            if a:
                return a, rejected
            rejected = True
        return None, rejected

    def check(self, a: dict, st: dict) -> None:
        sha = a["sha"]
        if a["expires"] < self.clock():
            raise Refuse("expired", final=True)
        if run(["git", "--git-dir", str(self.repo), "merge-base", "--is-ancestor", sha, "main"]).returncode:
            raise Refuse("not_in_main")
        done = st.get("deployed_sha")
        if done and run(["git", "--git-dir", str(self.repo), "merge-base", "--is-ancestor", done, sha]).returncode:
            raise Refuse("downgrade", final=True)
        self.ci(self.cfg, self.repo, sha)
        st["ci"] = "success"

    def preflight(self, st: dict):
        if not (self.app / ".env").is_file() or not self.db.is_file():
            raise Refuse("config")
        cur = self.docker.current()
        if not cur:  # откатываться было бы некуда
            raise Refuse("config")
        if st.get("deployed_sha") and cur[1] != st["deployed_sha"]:
            raise Refuse("manual_change")
        need = self.db.stat().st_size * 4 // (1 << 20) + MIN_FREE_MB
        if shutil.disk_usage(self.state_dir).free // (1 << 20) < need:
            raise Refuse("disk")
        return cur

    def source(self, sha: str, work: Path) -> Path:
        src, tar = work / "src", work / "src.tar"
        src.mkdir()
        git(self.repo, "archive", "--format=tar", "-o", str(tar), sha)
        if run(["tar", "-xf", str(tar), "-C", str(src)]).returncode:
            raise Refuse("build", final=True)
        for name in INFRA:
            want, have = src / name, self.app / name
            if want.is_file() != have.is_file() or (want.is_file() and want.read_bytes() != have.read_bytes()):
                raise Refuse("infra_differs")
        return src

    def backup(self, seq: int) -> Path:
        folder = self.state_dir / "backups"
        folder.mkdir(mode=0o700, exist_ok=True)
        dst = folder / f"before-{seq:09d}.db"
        if not sqlite_copy(self.db, dst):
            dst.unlink(missing_ok=True)
            raise Refuse("backup")
        for old in sorted(folder.glob("before-*.db"))[:-BACKUPS_KEEP]:
            old.unlink()
        return dst

    def confirmed(self, image: str) -> bool:
        for _ in range(18):
            cur = self.docker.current()
            if cur and cur[0] == image and self.docker.healthy():
                # второй замер: контейнер не упал сразу после первого ответа
                self.sleep(10)
                cur = self.docker.current()
                return bool(cur and cur[0] == image and self.docker.healthy())
            self.sleep(10)
        return False

    def rollback(self, previous: str, previous_id: str) -> bool:
        if not self.docker.stop():
            return False
        self.docker.use(previous)
        if not self.docker.dry_run_ok():
            return False  # приложение остаётся остановленным: запускать без гарантии DRY_RUN нельзя
        if not self.docker.has_cap_migration(previous):
            # docs/release-335.md, «Откат», шаг 3: старый код сам запустил бы все паузы по потолку
            try:
                c = sqlite3.connect(self.db, timeout=30)
                try:
                    if c.execute("SELECT 1 FROM sqlite_master WHERE name='cap_pauses'").fetchone():
                        c.execute("UPDATE cap_pauses SET resumed=1 WHERE resumed=0")
                        c.commit()
                finally:
                    c.close()
            except sqlite3.Error:
                return False
        return self.docker.up() and self.confirmed(previous_id)

    def deploy(self, a: dict, st: dict) -> None:
        current_image, _ = self.preflight(st)
        default = self.cfg["image"]
        with tempfile.TemporaryDirectory(dir=self.state_dir) as tmp:
            work = Path(tmp)
            src = self.source(a["sha"], work)
            image = self.docker.build(src, f"{default.split(':')[0]}:{a['sha']}", a["sha"])
            if not image:
                raise Refuse("build", final=True)
            backup = self.backup(a["seq"])
            trial = work / "data"
            trial.mkdir()
            shutil.copyfile(backup, trial / "wbads.db")
            if os.geteuid() == 0:  # пользователь контейнера
                os.chown(trial, 1000, 1000)
                os.chown(trial / "wbads.db", 1000, 1000)
            os.chmod(work, 0o711)
            if not self.docker.rehearse(image, trial):
                raise Refuse("migration", final=True)
        # Пока собирали, разрешение могли отозвать
        fetch(self.repo, self.cfg["url"])
        if self.next_approval(st)[0] != a:
            raise Refuse("revoked")
        previous = f"{default.split(':')[0]}:rollback"
        if not self.docker.tag(current_image, previous):
            raise Refuse("config")
        old_override = self.docker_override()
        self.docker.use(image)
        if not self.docker.dry_run_ok():
            self.restore_override(old_override)
            raise Refuse("dry_run", final=True)
        backup = self.backup(a["seq"])  # свежая копия прямо перед переключением
        st.update(blocker="interrupted", last_seq=a["seq"])
        self.save(st)
        if self.docker.up() and self.confirmed(image):
            self.docker.tag(image, default)  # обычный `docker compose up` не вернёт старую версию
            st.update(deployed_sha=a["sha"], blocker="none")
            return
        if self.rollback(previous, current_image):
            self.docker.tag(previous, default)
            st.pop("deployed_sha", None)  # на сервере прежний образ; его SHA берём только из метки
            cur = self.docker.current()
            if cur and cur[1]:
                st["deployed_sha"] = cur[1]
            raise Refuse("health", final=True)
        raise Refuse("rollback_failed", final=True)

    def docker_override(self):
        p = self.state_dir / "override.yml"
        return p.read_text() if p.exists() else None

    def restore_override(self, text) -> None:
        p = self.state_dir / "override.yml"
        if text is None:
            p.unlink(missing_ok=True)
        else:
            p.write_text(text)

    def run(self) -> str:
        """Один проход. Возвращает код: idle | ok | код из BLOCKERS | busy."""
        self.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        with open(self.state_dir / "lock", "w") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return "busy"
            st = self.load()
            if st.get("blocker") in HALT:
                return st["blocker"]
            a = None
            try:
                fetch(self.repo, self.cfg["url"])
                a, rejected = self.next_approval(st)
                if not a:
                    if rejected:
                        raise Refuse("approval")
                    return "idle"
                st.update(approved_sha=a["sha"], ci="unknown")
                self.check(a, st)
                self.deploy(a, st)
                code = "ok"
                st["blocker"] = "none"
            except Refuse as e:
                code = e.code
                st["blocker"] = code
                if e.code == "ci_failed":
                    st["ci"] = "failed"
                if e.final and a:
                    st["last_seq"] = a["seq"]
            st["last_attempt"] = f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(self.clock()))} {code}"
            self.save(st)
            return code


# ---------- установка ----------

class Paths:
    etc = Path("/etc/wb-release")
    lib = Path("/usr/local/lib/wb-release")
    cron = Path("/etc/cron.d/wb-ads-release")   # свой файл: чужие расписания не читаются и не меняются
    state = Path("/var/lib/wb-release")


def cron_text(paths) -> str:
    return ("# WB Ads: автовыпуск по подписанному разрешению. Выключить: release.py disable\n"
            "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin\n"
            f"*/10 * * * * root /usr/bin/env python3 {paths.lib}/release.py run >/dev/null 2>&1\n")


def install(args, paths=Paths, docker=None, apply=True) -> list:
    """Один раз: настройки и расписание. Ничего не выпускает: прежние разрешения помечаются обработанными."""
    app = Path(args.app).resolve()
    key = Path(args.key).read_text().strip().split()
    if len(key) < 2 or not key[0].startswith(("ssh-", "sk-", "ecdsa-")):
        raise SystemExit("--key: нужен открытый SSH-ключ владельца (файл .pub)")
    for need in (app / "docker-compose.yml", app / ".env", app / "data" / "wbads.db"):
        if not need.is_file():
            raise SystemExit(f"не готово: нет {need.name} в {app} — ничего не изменено")
    if args.token_file and not Path(args.token_file).is_file():
        raise SystemExit("--token-file не найден — ничего не изменено")
    plan = [f"настройки: {paths.etc}", f"программа: {paths.lib}/release.py", f"расписание: {paths.cron}",
            "выпуск не запускается; уже существующие разрешения не применяются"]
    if not apply:
        return plan
    docker = docker or Docker(app, paths.state)
    image = docker.default_image()
    if not image:
        raise SystemExit("не удалось узнать имя образа app — ничего не изменено")
    paths.state.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        fetch(paths.state / "repo.git", args.url)
    except Refuse:
        raise SystemExit("репозиторий не читается — расписание не включено") from None
    st_file = paths.state / "state.json"
    if not st_file.exists():
        # Номера неподписанных тегов не учитываем: ими можно было бы навсегда занять большой номер
        signers = paths.state / "signers.tmp"
        signers.write_text(f'owner namespaces="git" {key[0]} {key[1]}\n')
        seq = max((n for n, o in approvals(paths.state / "repo.git")
                   if read_approval(paths.state / "repo.git", signers, n, o)), default=0)
        signers.unlink()
        st_file.write_text(json.dumps({"last_seq": seq}))
    paths.etc.mkdir(mode=0o700, parents=True, exist_ok=True)
    (paths.etc / "allowed_signers").write_text(f'owner namespaces="git" {key[0]} {key[1]}\n')
    (paths.etc / "config.json").write_text(json.dumps(
        {"app": str(app), "state": str(paths.state), "url": args.url, "image": image,
         "token_file": args.token_file or ""}, indent=1))
    paths.lib.mkdir(mode=0o755, parents=True, exist_ok=True)
    # Программа копируется: новые выпуски её не подменяют, обновить — снова install после приёмки
    shutil.copyfile(__file__, paths.lib / "release.py")
    paths.cron.write_text(cron_text(paths))
    os.chmod(paths.cron, 0o644)
    return plan


def main(argv=None, paths=Paths) -> int:
    p = argparse.ArgumentParser(description="Автовыпуск WB Ads")
    p.add_argument("command", choices=("install", "dry-run", "status", "run", "disable", "ack"))
    p.add_argument("--app", default="/root/wb-ads-ai")
    p.add_argument("--url", default=f"git@github.com:{SLUG}.git")
    p.add_argument("--key", help="открытый SSH-ключ владельца для проверки подписи")
    p.add_argument("--token-file", help="файл с токеном GitHub только на чтение (проверка CI)")
    args = p.parse_args(argv)
    os.umask(0o077)
    if args.command == "disable":
        existed = paths.cron.exists()
        paths.cron.unlink(missing_ok=True)
        print("✓ автовыпуск выключен" if existed else "✓ уже выключен")
        return 0
    if args.command in ("install", "dry-run") and args.key:
        for line in install(args, paths, apply=args.command == "install"):
            print(line)
        print("✓ установлено" if args.command == "install" else "(ничего не изменено)")
        return 0
    cfg_file = paths.etc / "config.json"
    if not cfg_file.exists():
        print("не установлено" + (": для install/dry-run нужен --key" if args.command != "status" else ""))
        return 2
    r = Release(json.loads(cfg_file.read_text()), paths.etc)
    if args.command == "status":
        print(json.dumps(r.status() | {"schedule": "on" if paths.cron.exists() else "off"}, ensure_ascii=False))
    elif args.command == "dry-run":
        st = r.load()
        fetch(r.repo, r.cfg["url"])   # обновляет только закрытое зеркало
        a, rejected = r.next_approval(st)
        print(f"будет проверен к выпуску: {a['sha']}" if a else
              ("есть только непроверяемое разрешение" if rejected else "новых разрешений нет"))
        print("(ничего не выпущено)")
    elif args.command == "ack":
        st = r.load()
        st["blocker"] = "none"
        st.pop("deployed_sha", None)
        cur = r.docker.current()
        if cur and cur[1]:
            st["deployed_sha"] = cur[1]
        r.save(st)
        print("✓ блокер снят")
    else:
        code = r.run()
        print(code + (f": {BLOCKERS[code]}" if code in BLOCKERS else ""))
        return 0 if code in ("ok", "idle", "busy") else 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
