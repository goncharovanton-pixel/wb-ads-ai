"""Автовыпуск (agents-hq#405): настоящие git, SSH-подпись и SQLite; Docker и CI — заглушки. Без сети."""
import argparse
import importlib.util
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("wb_release", ROOT / "deploy" / "release.py")
rel = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rel)

pytestmark = pytest.mark.skipif(not shutil.which("ssh-keygen"), reason="нет ssh-keygen")


@pytest.fixture(autouse=True)
def _own_git_config(monkeypatch):
    """Чужие настройки git (своя программа подписи, hooks) не влияют на тест."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")


def sh(cwd, *args):
    return subprocess.run(args, cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


class FakeDocker:
    def __init__(self, state):
        self.state = state
        self.images = {"old": "", "new": ""}
        self.running = "old"
        self.selected = None
        self.fail = set()
        self.calls = []
        self.tags = {}

    def current(self):
        return (self.running, self.images[self.running]) if self.running else None

    def default_image(self):
        return "wb-ads-ai-app"

    def build(self, src, tag, sha):
        self.calls.append("build")
        if "build" in self.fail:
            return ""
        assert (src / "app.txt").is_file()
        self.images["new"] = sha
        return "new"

    def rehearse(self, image, data):
        assert (data / "wbads.db").is_file()
        return "migration" not in self.fail

    def has_cap_migration(self, image):
        return False

    def use(self, image):
        self.selected = image
        (self.state / "override.yml").write_text(image)

    def dry_run_ok(self, image):
        return "dry_run" not in self.fail and not ("dry_run_old" in self.fail and image.endswith("rollback"))

    def up(self):
        self.calls.append("up")
        image = self.tags.get(self.selected, self.selected)
        if image == "old" and "rollback" in self.fail:
            return False
        self.running = image
        return True

    def stop(self):
        self.running = None
        return True

    def healthy(self):
        return not (self.running == "new" and self.fail & {"health", "rollback", "dry_run_old"})

    def tag(self, image, name):
        self.tags[name] = self.tags.get(image, image)  # docker tag копирует образ, а не имя
        return True


class World:
    def __init__(self, tmp):
        self.tmp = tmp
        self.origin = tmp / "origin"
        self.origin.mkdir()
        sh(self.origin, "git", "init", "-q", "-b", "main")
        sh(self.origin, "git", "config", "user.email", "t@example.invalid")
        sh(self.origin, "git", "config", "user.name", "t")
        for key in ("owner", "stranger"):
            sh(tmp, "ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(tmp / key))
        self.sha = self.commit("v1")
        self.app = tmp / "app"
        (self.app / "data").mkdir(parents=True)
        (self.app / "deploy").mkdir()
        (self.app / ".env").write_text("SECRET_KEY=synthetic\n")
        (self.app / "docker-compose.yml").write_text("services: {}\n")
        c = sqlite3.connect(self.app / "data" / "wbads.db")
        c.executescript("create table t(v); insert into t values (1); create table cap_pauses(resumed int);"
                        "insert into cap_pauses values (0);")
        c.close()
        etc, state = tmp / "etc", tmp / "state"
        etc.mkdir()
        state.mkdir()
        pub = (tmp / "owner.pub").read_text().split()
        (etc / "allowed_signers").write_text(f'owner namespaces="git" {pub[0]} {pub[1]}\n')
        self.docker = FakeDocker(state)
        self.ci_code = None
        self.now = 1_000_000
        cfg = {"app": str(self.app), "state": str(state), "url": str(self.origin), "image": "wb-ads-ai-app"}
        self.r = rel.Release(cfg, etc, docker=self.docker, ci=self._ci, sleep=lambda s: None, clock=lambda: self.now)

    def _ci(self, cfg, repo, sha):
        if self.ci_code:
            raise rel.Refuse(self.ci_code)

    def commit(self, text):
        (self.origin / "app.txt").write_text(text)
        (self.origin / "docker-compose.yml").write_text("services: {}\n")
        sh(self.origin, "git", "add", "-A")
        sh(self.origin, "git", "commit", "-qm", text)
        return sh(self.origin, "git", "rev-parse", "HEAD")

    def approve(self, seq, sha=None, key="owner", expires=2_000_000, sign=True):
        sha = sha or self.sha
        msg = f"project: wb-ads-ai\nsha: {sha}\nreview: http://example.invalid/r\nexpires: {expires}"
        sign_args = ["-c", "gpg.format=ssh", "-c", f"user.signingkey={self.tmp / key}"]
        sh(self.origin, "git", *(sign_args if sign else []), "tag", "-s" if sign else "-a",
           "-f", f"wb-release/{seq}", sha, "-m", msg)

    def rows(self, sql):
        c = sqlite3.connect(self.app / "data" / "wbads.db")
        try:
            return c.execute(sql).fetchall()
        finally:
            c.close()


@pytest.fixture
def w(tmp_path):
    return World(tmp_path)


def test_without_approval_new_main_is_not_released(w):
    w.commit("v2")
    assert w.r.run() == "idle"
    assert w.docker.calls == []


def test_signed_approval_releases_exact_sha_once(w):
    approved = w.sha
    w.commit("v2")  # main ушёл вперёд: выпускается разрешённый, а не последний
    w.approve(1, sha=approved)
    assert w.r.run() == "ok"
    assert w.r.status()["running_sha"] == approved
    assert w.docker.tags["wb-ads-ai-app"] == "new"
    assert w.r.run() == "idle"
    assert w.docker.calls.count("up") == 1
    backup = next((w.r.state_dir / "backups").glob("*.db"))
    assert oct(backup.stat().st_mode)[-3:] == "600"


@pytest.mark.parametrize("kw", [{"sign": False}, {"key": "stranger"}])
def test_unsigned_or_foreign_signature_refused(w, kw):
    w.approve(1, **kw)
    assert w.r.run() == "approval"
    assert w.docker.calls == []


def test_unsigned_high_number_does_not_block_owner(w):
    w.approve(1)
    w.approve(999, sign=False)
    assert w.r.run() == "ok"


def test_signed_tag_copied_to_another_number_refused(w):
    w.approve(1)
    obj = sh(w.origin, "git", "rev-parse", "refs/tags/wb-release/1")
    sh(w.origin, "git", "update-ref", "refs/tags/wb-release/7", obj)
    sh(w.origin, "git", "update-ref", "-d", "refs/tags/wb-release/1")
    assert w.r.run() == "approval"


def test_expired_and_branch_sha_refused(w):
    w.approve(1, expires=10)
    assert w.r.run() == "expired"
    sh(w.origin, "git", "checkout", "-qb", "feature")
    other = w.commit("pr")
    sh(w.origin, "git", "checkout", "-q", "main")
    w.approve(2, sha=other)
    assert w.r.run() == "not_in_main"
    assert w.docker.calls == []


def test_downgrade_refused(w):
    old = w.sha
    w.sha = w.commit("v2")
    w.approve(1)
    assert w.r.run() == "ok"
    w.approve(2, sha=old)
    assert w.r.run() == "downgrade"


@pytest.mark.parametrize("code", ["ci_failed", "ci_unknown"])
def test_ci_not_green(w, code):
    w.approve(1)
    w.ci_code = code
    assert w.r.run() == code
    assert w.docker.calls == []
    w.ci_code = None
    assert w.r.run() == "ok"  # после восстановления то же разрешение действует


def test_infra_change_and_github_down_refused(w):
    w.approve(1)
    (w.app / "docker-compose.yml").write_text("services: {other: {}}\n")
    assert w.r.run() == "infra_differs"
    w.r.cfg["url"] = str(w.tmp / "nowhere")
    assert w.r.run() == "fetch"
    assert "up" not in w.docker.calls


@pytest.mark.parametrize("fail", ["build", "migration", "dry_run"])
def test_failure_before_switch_keeps_old_and_does_not_loop(w, fail):
    w.approve(1)
    w.docker.fail.add(fail)
    assert w.r.run() == fail
    assert w.docker.running == "old" and "up" not in w.docker.calls
    assert not (w.r.state_dir / "override.yml").exists()
    assert w.r.run() == "idle"


def test_broken_database_means_no_release(w):
    w.approve(1)
    (w.app / "data" / "wbads.db").write_bytes(b"not a database" * 100)
    assert w.r.run() == "backup"
    assert "up" not in w.docker.calls


def test_bad_health_rolls_back_without_losing_data(w):
    w.approve(1)
    real_up = w.docker.up

    def up():
        real_up()
        if w.docker.running == "new":  # кандидат успел записать
            c = sqlite3.connect(w.app / "data" / "wbads.db")
            c.execute("insert into t values (2)")
            c.commit()
            c.close()
        return True

    w.docker.up = up
    w.docker.fail.add("health")
    assert w.r.run() == "health"
    assert w.docker.running == "old"
    assert w.rows("select v from t") == [(1,), (2,)]           # копия не накатывается поверх новых данных
    assert w.rows("select resumed from cap_pauses") == [(1,)]  # release-335.md, шаг 3
    assert w.docker.tags["wb-ads-ai-app"] == "old"
    assert w.r.run() == "idle"


@pytest.mark.parametrize("fail", ["rollback", "dry_run_old"])
def test_rollback_failed_halts_everything(w, fail):
    w.approve(1)
    w.docker.fail.add(fail)
    assert w.r.run() == "rollback_failed"
    w.approve(2)
    ups = w.docker.calls.count("up")
    assert w.r.run() == "rollback_failed"
    assert w.docker.calls.count("up") == ups


def test_interrupted_switch_halts(w):
    w.approve(1)

    def up():
        raise KeyboardInterrupt

    w.docker.up = up
    with pytest.raises(KeyboardInterrupt):
        w.r.run()
    assert w.r.run() == "interrupted"


def test_manual_change_halts(w):
    w.approve(1)
    assert w.r.run() == "ok"
    w.docker.running = "old"
    w.sha = w.commit("v2")
    w.approve(2)
    assert w.r.run() == "manual_change"


def test_revoked_during_build(w):
    w.approve(1)
    real = w.docker.build

    def build(*a):
        sh(w.origin, "git", "tag", "-d", "wb-release/1")
        return real(*a)

    w.docker.build = build
    assert w.r.run() == "revoked"
    assert "up" not in w.docker.calls


def test_parallel_run_is_busy(w):
    import fcntl
    w.approve(1)
    with open(w.r.state_dir / "lock", "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        assert w.r.run() == "busy"
    assert w.docker.calls == []


def test_status_is_closed_format(w):
    s = w.r.status()
    assert set(s) == {"project", "approved_sha", "running_sha", "ci", "checked_at", "health", "last_attempt",
                      "blocker"}
    assert s["running_sha"] == "unknown"
    assert "synthetic" not in json.dumps(s)


def test_install_releases_nothing_is_idempotent_and_own_cron_only(w, tmp_path):
    w.approve(1)

    class P:
        etc, lib, state = tmp_path / "i-etc", tmp_path / "i-lib", tmp_path / "i-state"
        cron = tmp_path / "cron.d" / "wb-ads-release"

    P.cron.parent.mkdir()
    neighbour = P.cron.parent / "other"
    neighbour.write_text("keep")
    args = argparse.Namespace(app=str(w.app), url=str(w.origin), key=str(tmp_path / "owner.pub"), token_file=None)
    rel.install(args, P, docker=w.docker, apply=False)
    assert not P.etc.exists() and not P.cron.exists()
    rel.install(args, P, docker=w.docker)
    first = P.cron.read_text()
    rel.install(args, P, docker=w.docker)
    assert P.cron.read_text() == first
    assert json.loads((P.state / "state.json").read_text()) == {"last_seq": 1}  # старое разрешение не сработает
    assert w.docker.calls == []
    assert rel.main(["disable"], paths=P) == 0
    assert rel.main(["disable"], paths=P) == 0
    assert not P.cron.exists() and neighbour.read_text() == "keep"


def test_ci_check_reads_actions_runs(w, tmp_path):
    rel.fetch(w.r.repo, str(w.origin))
    token = tmp_path / "token"
    token.write_text("synthetic")

    def opener(runs):
        def go(req, timeout):
            return io.BytesIO(json.dumps({"workflow_runs": runs}).encode())
        return go

    def run(i, conclusion, **kw):
        return {"id": i, "path": rel.WORKFLOW, "head_sha": w.sha, "event": "pull_request", "conclusion": conclusion,
                "head_repository": {"full_name": rel.SLUG}} | kw

    cfg = {"token_file": str(token)}
    rel.ci_green(cfg, w.r.repo, w.sha, opener([run(1, "success")]))
    for runs, code in (([], "ci_unknown"), ([run(1, "success"), run(2, "failure")], "ci_failed"),
                       ([run(1, "success", head_repository={"full_name": "x/y"})], "ci_unknown"),
                       ([run(1, "success", path="other.yml")], "ci_unknown")):
        with pytest.raises(rel.Refuse) as e:
            rel.ci_green(cfg, w.r.repo, w.sha, opener(runs))
        assert e.value.code == code
    with pytest.raises(rel.Refuse):
        rel.ci_green({}, w.r.repo, w.sha, opener([run(1, "success")]))


def test_migration_rehearsal_code_runs_against_real_app(tmp_path):
    env = os.environ | {"DATABASE_URL": f"sqlite+aiosqlite:///{tmp_path / 'm.db'}", "DRY_RUN": "true"}
    subprocess.run([sys.executable, "-c", rel.MIGRATE], cwd=ROOT, env=env, check=True)
    c = sqlite3.connect(tmp_path / "m.db")
    assert c.execute("select count(*) from sqlite_master where name='cap_pauses'").fetchone()[0] == 1
    c.close()


def test_approve_script_produces_accepted_tag(w, tmp_path):
    clone = tmp_path / "owner-clone"
    sh(tmp_path, "git", "clone", "-q", str(w.origin), str(clone))
    sh(clone, "git", "config", "user.email", "t@example.invalid")
    sh(clone, "git", "config", "user.name", "t")
    (clone / "deploy").mkdir()
    shutil.copy(ROOT / "deploy" / "approve.sh", clone / "deploy" / "approve.sh")
    sh(clone, "bash", "deploy/approve.sh", w.sha, "http://example.invalid/r", str(tmp_path / "owner"))
    w.now = 1  # срок в теге настоящий
    assert w.r.run() == "ok"


# ---------- agents-hq#408: до границы переключения рабочая конфигурация не меняется ----------

def live(w):
    p = w.r.state_dir / "override.yml"
    return p.read_text() if p.exists() else None


def before_switch(w, previous):
    """Отказ до переключения: прежняя версия работает, конфигурация та же, up не вызывался."""
    assert live(w) == previous
    assert w.docker.running == "old" and "up" not in w.docker.calls


def during_rehearse(w, action):
    real = w.docker.rehearse

    def rehearse(*a):
        ok = real(*a)
        action()
        return ok

    w.docker.rehearse = rehearse


def second_backup(w, error):
    real, seen = w.r.backup, []

    def backup(seq):
        seen.append(seq)
        if len(seen) == 2:
            raise error
        return real(seq)

    w.r.backup = backup


@pytest.fixture(params=[None, "previous release\n"], ids=["no-override", "override"])
def previous(w, request):
    if request.param:
        (w.r.state_dir / "override.yml").write_text(request.param)
    return request.param


def test_second_backup_refusal_keeps_live_config(w, previous):
    w.approve(1)
    second_backup(w, rel.Refuse("backup"))
    assert w.r.run() == "backup"
    before_switch(w, previous)
    assert w.r.run() == "ok"  # следующий cron: то же разрешение, свежая копия


def test_sudden_stop_before_switch_keeps_live_config(w, previous):
    w.approve(1)
    second_backup(w, KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt):
        w.r.run()
    before_switch(w, previous)
    assert w.r.run() == "ok"


def test_interrupted_is_on_disk_before_live_config_changes(w, previous):
    w.approve(1)
    seen = []

    def use(image):
        seen.append(w.r.load()["blocker"])
        raise KeyboardInterrupt

    w.docker.use = use
    with pytest.raises(KeyboardInterrupt):
        w.r.run()
    assert seen == ["interrupted"]
    before_switch(w, previous)
    assert w.r.run() == "interrupted"


def test_state_write_error_does_not_touch_live_config(w, previous):
    w.approve(1)
    real = w.r.save

    def save(st):
        if st.get("blocker") == "interrupted":
            raise OSError("disk full")
        real(st)

    w.r.save = save
    with pytest.raises(OSError):
        w.r.run()
    before_switch(w, previous)


def half_written(w):
    def use(image):
        (w.r.state_dir / "override.yml").write_text("half")
        raise OSError("disk full")

    w.docker.use = use


def test_config_write_error_restores_previous(w, previous):
    w.approve(1)
    half_written(w)
    assert w.r.run() == "switch"
    before_switch(w, previous)
    assert w.r.load().get("last_seq", 0) == 0  # разрешение не израсходовано


def test_config_restore_error_halts(w, previous):
    w.approve(1)
    half_written(w)

    def restore(text):
        raise OSError("read-only")

    w.r.restore_override = restore
    assert w.r.run() == "interrupted"
    assert "up" not in w.docker.calls
    assert w.r.run() == "interrupted"


def test_expired_during_preparation(w, previous):
    w.approve(1, expires=w.now + 1)
    during_rehearse(w, lambda: setattr(w, "now", w.now + 2))
    assert w.r.run() == "expired"
    before_switch(w, previous)
    assert w.r.run() == "idle"


def test_expired_during_final_ci_check(w):
    w.approve(1, expires=w.now + 1)
    calls = []

    def ci(cfg, repo, sha):
        calls.append(sha)
        if len(calls) == 2:
            w.now += 2

    w.r.ci = ci
    assert w.r.run() == "expired"
    before_switch(w, None)


@pytest.mark.parametrize("code,shown", [("ci_failed", "failed"), ("ci_unknown", "unknown")])
def test_ci_changes_during_preparation(w, previous, code, shown):
    w.approve(1)
    during_rehearse(w, lambda: setattr(w, "ci_code", code))
    assert w.r.run() == code
    before_switch(w, previous)
    assert w.r.load()["ci"] == shown


def test_sha_leaves_main_during_preparation(w):
    first = w.sha
    w.sha = w.commit("v2")
    w.approve(1)
    during_rehearse(w, lambda: sh(w.origin, "git", "reset", "-q", "--hard", first))
    assert w.r.run() == "not_in_main"
    before_switch(w, None)


@pytest.mark.parametrize("change,code", [("state", "downgrade"), ("server", "config"), ("key", "revoked")])
def test_state_changes_during_preparation(w, change, code):
    first = w.sha
    w.sha = w.commit("v2")
    newer = w.commit("v3")
    w.approve(1, sha=w.sha)
    st = {}

    def act():
        if change == "state":
            st_real = w.r.check

            def check(a, state):
                state["deployed_sha"] = newer
                st_real(a, state)

            w.r.check = check
        elif change == "server":
            w.docker.running = None
        else:
            (w.r.etc / "allowed_signers").write_text("")

    during_rehearse(w, act)
    assert w.r.run() == code, (first, st)
    assert live(w) is None and "up" not in w.docker.calls


def test_failed_fresh_backup_keeps_earlier_verified_copy(w):
    w.r.state_dir.mkdir(exist_ok=True)
    good = w.r.backup(1)
    before = good.read_bytes()
    (w.app / "data" / "wbads.db").write_bytes(b"not a database" * 100)
    with pytest.raises(rel.Refuse):
        w.r.backup(1)
    assert good.read_bytes() == before
    assert list(good.parent.iterdir()) == [good]


@pytest.mark.parametrize("fail", [[], ["health"]], ids=["after-start", "after-rollback"])
def test_default_tag_failure_is_not_success(w, fail):
    w.approve(1)
    w.docker.fail.update(fail)
    real = w.docker.tag
    w.docker.tag = lambda image, name: False if name == "wb-ads-ai-app" else real(image, name)
    assert w.r.run() == "default_tag"
    assert w.r.run() == "default_tag"  # следующий cron ничего не делает
    assert w.docker.calls.count("up") == (2 if fail else 1)
    assert w.r.ack() is False
    w.docker.tag = real
    assert w.r.ack() is True
    assert w.docker.tags["wb-ads-ai-app"] == w.docker.running
    assert w.r.load()["blocker"] == "none"


def test_url_with_credentials_is_not_stored(w, tmp_path):
    class P:
        etc, lib, state, cron = tmp_path / "e", tmp_path / "l", tmp_path / "s", tmp_path / "c"

    args = argparse.Namespace(app=str(w.app), url="https://x:synthetic@github.com/o/r.git",
                              key=str(tmp_path / "owner.pub"), token_file=None)
    with pytest.raises(SystemExit) as e:
        rel.install(args, P, docker=w.docker)
    assert "synthetic" not in str(e.value) and not P.etc.exists()
