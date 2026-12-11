"""agent-ops install-hooks: per clone, never clobbers, chains, bakes in its path, verifies."""
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from agent_ops import install as inst
from agent_ops.install import InstallError, pin

ROOT_ = Path(__file__).resolve().parent.parent


def install_hooks(repo, **kw):
    """These tests exercise the working tree's hooks, so bake this checkout in. The pinned default
    (a release of a commit) has its own tests below."""
    kw.setdefault("home", ROOT_)
    return inst.install_hooks(repo, **kw)

ROOT = Path(__file__).resolve().parent.parent
pytestmark = pytest.mark.skipif(not (ROOT / ".venv/bin/python").exists(), reason="needs the project venv")


@pytest.fixture
def env(tmp_path, monkeypatch):
    for k in list(os.environ):
        if k.startswith(("CLAUDE", "AGENT_OPS", "GIT_")):
            monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("AGENT_OPS_DB", str(tmp_path / "ops.db"))
    monkeypatch.setenv("AGENT_OPS_CLAUDE_SESSIONS", str(tmp_path / "sessions"))
    monkeypatch.setenv("AGENT_OPS_CLAUDE_PROJECTS", str(tmp_path / "projects"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))  # the $HOME default must not be what finds the install
    return dict(os.environ)


def git(cwd, *args, env, check=True):
    return subprocess.run(["git", *args], cwd=cwd, env=env, check=check, capture_output=True, text=True)


@pytest.fixture
def clone(tmp_path, env):
    bare, w = tmp_path / "o.git", tmp_path / "w"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(bare), env=env)
    git(tmp_path, "clone", "-q", str(bare), str(w), env=env)
    for k, v in [("user.name", "t"), ("user.email", "t@t"), ("commit.gpgsign", "false")]:
        git(w, "config", k, v, env=env)
    (w / "a").write_text("a")
    git(w, "add", "a", env=env)
    git(w, "commit", "-q", "-m", "base", env=env)
    git(w, "push", "-q", "origin", "main", env=env)
    return w


def test_installs_into_this_clones_hooks_dir_with_the_path_baked_in(clone, env):
    out = install_hooks(clone)
    hooks = clone / ".git" / "hooks"
    for name in ("pre-push", "prepare-commit-msg"):
        text = (hooks / name).read_text()
        assert f"AO=${{AGENT_OPS_HOME:-{ROOT}}}" in text and os.access(hooks / name, os.X_OK)
    assert git(clone, "config", "--get", "core.hooksPath", env=env, check=False).stdout == ""  # untracked, per clone
    assert any(line.startswith("verified") for line in out), out
    # And it works with $HOME pointing nowhere near the install:
    (clone / "b").write_text("b")
    git(clone, "add", "b", env=env)
    git(clone, "commit", "-q", "-m", "docs: b", env=dict(env, CLAUDE_CODE_SESSION_ID="sess-a", AGENT_OPS_OWNER="a/1"))
    assert "Agent-Session: sess-a a/1" in git(clone, "log", "-1", "--format=%B", env=env).stdout
    p = git(clone, "push", "origin", "main", env=dict(env, CLAUDE_CODE_SESSION_ID="sess-a"))
    assert "NOT checked" not in p.stderr, p.stderr


def test_a_foreign_hook_is_never_overwritten(clone):
    mine = clone / ".git" / "hooks" / "pre-push"
    mine.write_text("#!/bin/sh\necho theirs\n")
    with pytest.raises(InstallError, match="not overwriting"):
        install_hooks(clone)
    assert mine.read_text() == "#!/bin/sh\necho theirs\n"
    assert not (clone / ".git" / "hooks" / "prepare-commit-msg").exists()  # refusal leaves the clone untouched


def test_chain_keeps_the_foreign_hook_and_runs_it_first(clone, env):
    hooks = clone / ".git" / "hooks"
    (hooks / "pre-push").write_text("#!/bin/sh\necho 'local hook says no' >&2\nexit 1\n")
    (hooks / "pre-push").chmod(0o755)
    out = install_hooks(clone, chain=True)
    assert (hooks / "pre-push.local").exists() and any("pre-push.local" in line for line in out)
    (clone / "b").write_text("b")
    git(clone, "add", "b", env=env)
    git(clone, "commit", "-q", "-m", "b", env=env)
    p = git(clone, "push", "origin", "main", env=env, check=False)
    assert p.returncode != 0 and "local hook says no" in p.stderr, p.stderr


def test_reinstall_upgrades_our_own_hooks(clone):
    install_hooks(clone)
    hook = clone / ".git" / "hooks" / "pre-push"
    hook.write_text(hook.read_text() + "\n# old version\n")
    install_hooks(clone)
    assert "# old version" not in hook.read_text()


def test_tracked_sets_hooks_path_and_trailer_is_configured(clone, env):
    install_hooks(clone, tracked=True, trailer="id")
    assert git(clone, "config", "--get", "core.hooksPath", env=env).stdout.strip() == ".githooks"
    assert (clone / ".githooks" / "pre-push").exists()
    assert git(clone, "config", "--get", "agentops.trailer", env=env).stdout.strip() == "id"
    # A tracked hook is shared by every clone: the $HOME default, never this machine's path
    for name in ("pre-push", "prepare-commit-msg"):
        body = (clone / ".githooks" / name).read_text()
        assert "AO=${AGENT_OPS_HOME:-$HOME/.local/share/agent-ops/current}" in body
        assert str(Path.home()) not in body.split("AO=", 1)[1].splitlines()[0]


def test_tracked_with_a_home_path_says_the_shared_hooks_keep_the_default(clone, env):
    out = install_hooks(clone, tracked=True)          # the wrapper passes home= this checkout
    assert any("--tracked hooks keep the $HOME default" in line for line in out)


def test_an_install_without_a_venv_is_refused(clone, tmp_path):
    fake = tmp_path / "fake-home"
    (fake / "githooks").mkdir(parents=True)
    with pytest.raises(InstallError, match=r"\.venv/bin/python missing"):
        install_hooks(clone, home=fake)


def test_the_cli_reports_a_refusal(clone, env):
    (clone / ".git" / "hooks" / "prepare-commit-msg").write_text("#!/bin/sh\n")
    p = subprocess.run([str(ROOT / ".venv/bin/agent-ops"), "install-hooks", str(clone)], env=env,
                       capture_output=True, text=True)
    assert p.returncode == 1 and "REFUSING" in p.stderr and "--chain" in p.stderr, p.stderr


# --- pinned releases -----------------------------------------------------------------------

@pytest.fixture
def src(tmp_path, env):
    """A throwaway agent-ops source repo: this checkout's files as they are now, committed."""
    d = tmp_path / "ao-src"
    shutil.copytree(ROOT, d, ignore=shutil.ignore_patterns(".git", ".venv", "__pycache__", ".pytest_cache"))
    (d / ".venv").symlink_to(ROOT / ".venv")
    git(d, "init", "-q", "-b", "main", env=env)
    for k, v in [("user.name", "t"), ("user.email", "t@t"), ("commit.gpgsign", "false")]:
        git(d, "config", k, v, env=env)
    (d / ".gitignore").write_text(".venv\n")
    git(d, "add", "-A", env=env)
    git(d, "commit", "-q", "-m", "v1", env=env)
    return d


def test_pin_exports_a_commit_not_the_working_tree(src, env):
    (src / "scripts" / "unpushed_by_session.py").write_text("def (\n")      # uncommitted breakage
    out = pin(root=src)
    cur = inst.current()
    assert cur.is_symlink() and "pinned" in out[0]
    assert "def (" not in (cur / "scripts" / "unpushed_by_session.py").read_text()
    assert (cur / ".venv" / "bin" / "python").exists()


def test_a_broken_commit_is_never_pinned_and_current_stays(src, env):
    pin(root=src)
    before = os.readlink(inst.current())
    (src / "scripts" / "unpushed_by_session.py").write_text("def (\n")
    git(src, "commit", "-qam", "broken", env=env)
    with pytest.raises(InstallError, match="does not compile"):
        pin(root=src)
    assert os.readlink(inst.current()) == before


def test_pin_rolls_back_to_an_older_commit(src, env):
    pin(root=src)
    v1 = os.readlink(inst.current())
    (src / "README.md").write_text("v2\n")
    git(src, "commit", "-qam", "v2", env=env)
    out = pin(root=src)
    assert os.readlink(inst.current()) != v1 and "was" in out[0]
    with pytest.raises(inst.PinRaceError, match="does not contain it"):   # pin race guard
        pin("HEAD~1", root=src)
    pin("HEAD~1", root=src, rollback=True)
    assert os.readlink(inst.current()) == v1


def test_a_pin_that_would_undo_a_newer_pin_is_refused_and_current_stays(src, env):
    """B pinned an older tested commit a minute after A pinned a newer one."""
    pin(root=src)
    (src / "README.md").write_text("v2\n")
    git(src, "commit", "-qam", "v2", env=env)
    pin(root=src)                                          # A: forward, contains v1 → allowed
    newer = os.readlink(inst.current())
    with pytest.raises(inst.PinRaceError, match="1 commit\\(s\\) of the pinned release would be dropped"):
        pin("HEAD~1", root=src)                            # B: older
    assert os.readlink(inst.current()) == newer


def test_a_sideways_pin_is_refused_without_rollback(src, env):
    pin(root=src)
    git(src, "checkout", "-qb", "side", env=env)
    (src / "README.md").write_text("side\n")
    git(src, "commit", "-qam", "side", env=env)
    side = git(src, "rev-parse", "HEAD", env=env).stdout.strip()
    git(src, "checkout", "-q", "main", env=env)
    (src / "README.md").write_text("main2\n")
    git(src, "commit", "-qam", "main2", env=env)
    pin(root=src)
    with pytest.raises(inst.PinRaceError):
        pin(side, root=src)


def test_from_refuses_when_current_is_not_what_the_caller_read(src, env):
    pin(root=src)
    seen = os.readlink(inst.current()).rsplit("/", 1)[1]
    (src / "README.md").write_text("v2\n")
    git(src, "commit", "-qam", "v2", env=env)
    with pytest.raises(inst.PinRaceError, match="someone pinned since you read it"):
        pin(root=src, expect="0000000")
    assert "pinned" in pin(root=src, expect=seen[:7])[0]


def test_a_pin_landing_while_this_one_builds_stops_the_switch(src, env, monkeypatch):
    pin(root=src)
    (src / "README.md").write_text("v2\n")
    git(src, "commit", "-qam", "v2", env=env)
    real_smoke = inst._smoke

    def other_session_pins_meanwhile(rel):
        real_smoke(rel)
        cur = inst.current()
        tmp = cur.with_name(".other")
        tmp.symlink_to(rel.with_name("elsewhere"))
        os.replace(tmp, cur)

    monkeypatch.setattr(inst, "_smoke", other_session_pins_meanwhile)
    with pytest.raises(inst.PinRaceError, match="while this pin was building"):
        pin(root=src)
    assert os.readlink(inst.current()).endswith("elsewhere")


def test_the_default_install_bakes_the_pinned_current(clone, src, env, monkeypatch):
    monkeypatch.setattr(inst, "checkout_root", lambda: src)
    out = inst.install_hooks(clone)
    text = (clone / ".git" / "hooks" / "pre-push").read_text()
    assert f"AO=${{AGENT_OPS_HOME:-{inst.current()}}}" in text, text[:400]
    assert any("move it with `agent-ops pin" in line for line in out), out


def test_pin_names_the_clones_it_moves_and_journals_it(clone, src, env, monkeypatch, tmp_path):
    """`current` is shared by every clone on the machine; a pin must say so."""
    monkeypatch.setattr(inst, "checkout_root", lambda: src)
    inst.install_hooks(clone)
    out = pin(root=src)
    assert out[1] == f"this moves the hooks of 1 recorded clone(s): {clone.resolve()}", out
    inst.install_hooks(clone, home=ROOT)                  # re-installed onto a working tree: no longer on current
    assert "0 recorded clone(s)" in pin(root=src)[1]
    monkeypatch.setattr(inst, "checkout_root", lambda: src)
    db = tmp_path / "pin.db"
    p = subprocess.run([str(ROOT / ".venv/bin/python"), "-m", "agent_ops.cli", "--db", str(db), "pin"],
                       cwd=src, env=dict(env, PYTHONPATH=str(src / "src")), capture_output=True, text=True)
    assert p.returncode == 0, p.stderr
    j = subprocess.run([str(ROOT / ".venv/bin/python"), "-m", "agent_ops.cli", "--db", str(db), "journal",
                        "agent-ops-pin"], env=env, capture_output=True, text=True)
    assert "pinned" in j.stdout and "clone(s)" in j.stdout, j.stdout + j.stderr


# ── release lag and doctor (a machine once ran a release 15 commits behind for 12 days) ──

def _repo_with_commits(tmp_path, env):
    r = tmp_path / "ao"
    r.mkdir()
    git(r, "init", "-q", "-b", "main", env=env)
    for k, v in [("user.name", "t"), ("user.email", "t@t"), ("commit.gpgsign", "false")]:
        git(r, "config", k, v, env=env)
    (r / "src").mkdir()
    (r / "src" / "a.py").write_text("x = 1\n")
    git(r, "add", ".", env=env)
    git(r, "commit", "-q", "-m", "code", env=env)
    return r, git(r, "rev-parse", "HEAD", env=env).stdout.strip()


def test_release_lag_counts_code_commits_only(tmp_path, env, monkeypatch):
    r, sha = _repo_with_commits(tmp_path, env)
    live = tmp_path / "live"
    (live / "releases").mkdir(parents=True)
    (live / "current").symlink_to(f"releases/{sha[:12]}")
    monkeypatch.setenv("AGENT_OPS_LIVE", str(live))
    assert inst.release_lag(r) is None
    (r / "docs.md").write_text("d")
    git(r, "add", ".", env=env)
    git(r, "commit", "-q", "-m", "docs only", env=env)
    assert inst.release_lag(r) is None, "a docs-only commit doesn't make the pin stale"
    (r / "src" / "a.py").write_text("x = 2\n")
    git(r, "commit", "-qam", "code 2", env=env)
    assert "1 code commit(s)" in inst.release_lag(r)


def test_doctor_warns_about_a_clone_on_current_missing_from_the_list(tmp_path, env, monkeypatch):
    live = tmp_path / "live"
    live.mkdir()
    monkeypatch.setenv("AGENT_OPS_LIVE", str(live))
    roots = tmp_path / "src"
    c = roots / "collection"
    c.mkdir(parents=True)
    git(c, "init", "-q", env=env)
    (c / ".git" / "hooks" / "pre-push").write_text(f"# agent-ops-hook\nAO=${{AGENT_OPS_HOME:-{live / 'current'}}}\n")
    monkeypatch.setenv("AGENT_OPS_SCAN_ROOTS", str(roots))
    out = inst.doctor(root=tmp_path)
    assert any(line.startswith("WARN") and "collection" in line and "not in" in line for line in out), out
    (live / "clones").write_text(f"{c}\n")
    assert not any("collection" in line and line.startswith("WARN") for line in inst.doctor(root=tmp_path))


def test_release_lag_from_an_exported_release_uses_the_recorded_clone(tmp_path, env, monkeypatch):
    """Doctor run through `current` (an export: githooks/ + scripts/, no .git) said the pin was
    "not in this checkout's history". From a release it must compare with the recorded clone instead."""
    r, sha = _repo_with_commits(tmp_path, env)
    live = tmp_path / "live"
    rel = live / "releases" / sha[:12]
    (rel / "githooks").mkdir(parents=True)
    (rel / "scripts").mkdir()
    (rel / "src" / "agent_ops").mkdir(parents=True)
    (live / "current").symlink_to(f"releases/{sha[:12]}")
    monkeypatch.setenv("AGENT_OPS_LIVE", str(live))
    monkeypatch.setattr(inst.Path, "resolve", lambda self: rel / "src" / "agent_ops" / "install.py"
                        if self.name == "install.py" else type(self)(os.path.realpath(self)))
    with pytest.raises(inst.InstallError, match="exported release"):
        inst.checkout_root()
    with pytest.raises(inst.InstallError, match="no agent-ops-mcp clone"):
        inst.release_lag()
    (r / "githooks").mkdir()
    clone = tmp_path / "agent-ops-mcp"
    clone.symlink_to(r)
    (live / "clones").write_text(f"{clone}\n")
    assert inst.release_lag() is None
    assert not any(line.startswith("WARN pinned") for line in inst.doctor())


def test_a_release_venv_runs_the_release_without_pythonpath(src, env):
    """current/.venv used to be a symlink to the checkout venv, whose editable .pth won without
    PYTHONPATH, so `current/.venv/bin/agent-ops` and an .mcp.json launching agent-ops-mcp ran the checkout."""
    pin(root=src)
    cur = Path(os.path.realpath(inst.current()))
    assert not (cur / ".venv").is_symlink()
    clean = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    for cmd in ([str(cur / ".venv/bin/python"), "-c", "import agent_ops; print(agent_ops.__file__)"],
                [str(cur / ".venv/bin/agent-ops"), "resources"]):
        p = subprocess.run(cmd, env=clean, capture_output=True, text=True)
        assert p.returncode == 0, p.stderr
    p = subprocess.run([str(cur / ".venv/bin/python"), "-c", "import agent_ops; print(agent_ops.__file__)"],
                       env=clean, capture_output=True, text=True)
    assert p.stdout.strip().startswith(str(cur / "src")), p.stdout
    # an old-layout release (symlinked venv) is upgraded by the next pin of the same commit
    shutil.rmtree(cur / ".venv")
    (cur / ".venv").symlink_to(ROOT / ".venv")
    pin(root=src)
    assert not (cur / ".venv").is_symlink() and (cur / ".venv/bin/agent-ops").exists()


# ── hook bodies vs the release (4 clones once ran a pre-v2 pre-push while doctor said "running current") ──

def test_hook_body_differs_ignores_the_baked_ao_line():
    rel = "#!/bin/bash\n# agent-ops-hook\nAO=${AGENT_OPS_HOME:-$HOME/.local/share/agent-ops/current}   # a pinned release\necho x\n"
    baked = rel.replace("$HOME/.local/share/agent-ops/current", "/srv/live/current")
    assert inst.hook_body_differs(baked, rel) == 0
    assert inst.hook_body_differs(baked + "echo extra\n", rel) == 1


def test_doctor_warns_when_an_installed_hook_body_is_not_the_releases(tmp_path, env, monkeypatch):
    live = tmp_path / "live"
    rel = live / "releases" / "abc"
    (rel / "githooks").mkdir(parents=True)
    body = "#!/bin/bash\n# agent-ops-hook\nAO=${AGENT_OPS_HOME:-$HOME/.local/share/agent-ops/current}\necho v2\n"
    for h in inst.HOOKS:
        (rel / "githooks" / h).write_text(body)
    (live / "current").symlink_to("releases/abc")
    monkeypatch.setenv("AGENT_OPS_LIVE", str(live))
    monkeypatch.setenv("AGENT_OPS_SCAN_ROOTS", str(tmp_path / "none"))
    c = tmp_path / "notes"
    c.mkdir()
    git(c, "init", "-q", env=env)
    baked = body.replace("$HOME/.local/share/agent-ops/current", str(live / "current"))
    (c / ".git" / "hooks" / "pre-push").write_text(baked + "echo pre-v2 extra\n")       # stale body
    (c / ".git" / "hooks" / "prepare-commit-msg").write_text(baked)                    # current body
    (live / "clones").write_text(f"{c}\n")
    out = inst.doctor(root=tmp_path)
    warn = [line for line in out if line.startswith("WARN hooks:")]
    assert len(warn) == 1 and str(c) in warn[0] and "pre-push differs from the release (1 code lines)" in warn[0] \
        and f"install-hooks {c}" in warn[0], out
    assert "hook bodies equal to the release: 0 of 1 listed clone(s)" in out, out
    (c / ".git" / "hooks" / "pre-push").write_text(baked)
    out = inst.doctor(root=tmp_path)
    assert not any(line.startswith("WARN hooks:") for line in out), out
    assert f"hooks: {c}: pre-push = release, prepare-commit-msg = release" in out, out
    assert "hook bodies equal to the release: 1 of 1 listed clone(s)" in out, out


def test_pin_says_when_hook_bodies_changed_between_releases(clone, src, env, monkeypatch):
    monkeypatch.setattr(inst, "checkout_root", lambda: src)
    inst.install_hooks(clone)
    (src / "README.md").write_text("v2\n")
    git(src, "commit", "-qam", "docs", env=env)
    out = pin(root=src)
    assert "hook bodies unchanged" in out, out
    hook = src / "githooks" / "pre-push"
    hook.write_text(hook.read_text() + "\ntrue  # v3 code line\n")   # a code change (comments alone: see below)
    git(src, "commit", "-qam", "hook change", env=env)
    out = pin(root=src)
    line = [msg for msg in out if msg.startswith("hook bodies changed")]
    assert line and "(pre-push)" in line[0] and str(clone.resolve()) in line[0], out


def test_cli_pin_refusal_names_the_last_pin(src, env, monkeypatch, tmp_path):
    db = tmp_path / "pin.db"
    def run(*a):
        return subprocess.run([str(ROOT / ".venv/bin/python"), "-m", "agent_ops.cli", "--db", str(db),
                               "--owner", "sess-a", "pin", *a], cwd=src,
                              env=dict(env, PYTHONPATH=str(src / "src")), capture_output=True, text=True)
    assert run().returncode == 0
    (src / "README.md").write_text("v2\n")
    git(src, "commit", "-qam", "v2", env=env)
    assert run().returncode == 0
    p = run("HEAD~1")
    assert p.returncode == 1 and "REFUSING:" in p.stderr and "last pin:" in p.stderr and "sess-a" in p.stderr, p.stderr
    assert run("HEAD~1", "--rollback").returncode == 0



def test_doctor_and_pin_treat_a_comment_only_hook_change_as_harmless(clone, src, env, monkeypatch):
    """A commit that only renamed things in comments turned doctor all-WARN and pin asked for re-installs."""
    monkeypatch.setattr(inst, "checkout_root", lambda: src)
    inst.install_hooks(clone)
    pin(root=src)
    for name in ("pre-push", "prepare-commit-msg"):
        h = src / "githooks" / name
        h.write_text(h.read_text().replace("\n# ", "\n# (reworded) ", 1))
    git(src, "commit", "-qam", "comments only", env=env)
    out = pin(root=src)
    assert any(line.startswith("hook comments changed only") for line in out), out
    lines = inst.doctor(root=src)
    assert not any(line.startswith("WARN hooks") for line in lines), lines
    assert any("except comments" in line for line in lines) and any("differ in comments only" in line for line in lines), lines
    h = src / "githooks" / "pre-push"
    h.write_text(h.read_text() + "\ntrue  # a code line\n")
    git(src, "commit", "-qam", "code", env=env)
    assert any(line.startswith("hook bodies changed (pre-push)") for line in pin(root=src))
    assert any(line.startswith("WARN hooks") and "code lines" in line for line in inst.doctor(root=src))


def test_pin_run_from_a_release_finds_the_checkout_under_the_scan_roots(src, env, monkeypatch, tmp_path):
    """A common habit is current/.venv/bin/agent-ops pin, which refused."""
    pin(root=src)
    roots = tmp_path / "roots"
    roots.mkdir()
    (roots / "agent-ops-mcp").symlink_to(src)
    monkeypatch.setenv("AGENT_OPS_SCAN_ROOTS", str(roots))

    def from_a_release():
        raise InstallError("x is an exported release, not a git checkout")

    monkeypatch.setattr(inst, "checkout_root", from_a_release)
    (src / "README.md").write_text("v2\n")
    git(src, "commit", "-qam", "v2", env=env)
    out = pin()
    assert "ref resolved in the checkout" in out[0], out


# ── a deleted scratch clone stayed on the list and doctor WARNed ──
def test_doctor_notes_a_listed_clone_whose_folder_is_gone_without_warn(tmp_path, env, monkeypatch):
    live = tmp_path / "live"
    live.mkdir()
    monkeypatch.setenv("AGENT_OPS_LIVE", str(live))
    monkeypatch.setenv("AGENT_OPS_SCAN_ROOTS", str(tmp_path / "none"))
    (live / "clones").write_text(f"{tmp_path / 'deleted-scratch'}\n")
    out = inst.doctor(root=tmp_path)
    assert not any(line.startswith("WARN") and "deleted-scratch" in line for line in out), out
    assert any(line.startswith("clones listed 0") and "folder is gone" in line and "deleted-scratch" in line for line in out), out


def test_remember_drops_gone_folders_and_skips_scratch_clones(tmp_path, monkeypatch):
    live = tmp_path / "live"
    live.mkdir()
    monkeypatch.setenv("AGENT_OPS_LIVE", str(live))
    real = tmp_path / "real"
    real.mkdir()
    (live / "clones").write_text(f"{tmp_path / 'gone'}\n")
    assert inst._remember_clone(real) is True                 # live root under tmp too: a test, recorded
    assert (live / "clones").read_text() == f"{real}\n", "the gone folder is dropped on the way"
    monkeypatch.setenv("AGENT_OPS_LIVE", str(Path.home() / ".no-such-live-root-for-test"))
    monkeypatch.setattr(inst.tempfile, "gettempdir", lambda: str(tmp_path))
    assert inst._is_scratch(real) and inst._remember_clone(real) is False
