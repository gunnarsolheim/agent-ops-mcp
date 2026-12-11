import io as _io
import json as _json
import subprocess as _sp
import sys as _sys

import pytest


@pytest.fixture(autouse=True)
def _no_real_resource_registry(monkeypatch, tmp_path):
    """Never read the operator's ~/.config/agent-ops/resources.toml: with it,
    every test name like "console-a" would be an unregistered resource."""
    monkeypatch.setenv("AGENT_OPS_RESOURCES", str(tmp_path / "no-resources.toml"))


# --- guardrails (tests/test_guardrails_*.py) ---------------------------------------------------------

def short_hash(sha: str) -> str:
    """The shortest prefix (7-10 chars) that the hooks read as a hash, else the full sha. About 4 % of
    7-char prefixes are all digits, which the hooks skip by design; a test that used sha[:7] blindly
    failed that often."""
    from agent_ops.guardrails._hook import is_hashlike
    return next((sha[:k] for k in range(7, 11) if is_hashlike(sha[:k])), sha)


class _Repo:
    """A clone with an upstream (a bare repo next to it), for the git-dependent guardrail hooks."""

    def __init__(self, root):
        self.remote = root / "remote.git"
        self.path = root / "work"
        _sp.run(["git", "init", "-q", "--bare", "-b", "main", str(self.remote)], check=True)
        _sp.run(["git", "clone", "-q", str(self.remote), str(self.path)], check=True, capture_output=True)
        self.git("symbolic-ref", "HEAD", "refs/heads/main")
        self.commit("initial")
        self.git("push", "-q", "-u", "origin", "main")

    def git(self, *args) -> str:
        return _sp.run(["git", "-C", str(self.path), *args], check=True, capture_output=True, text=True).stdout.strip()

    def commit(self, msg: str, name: str | None = None) -> str:
        f = self.path / (name or f"f{len(list(self.path.iterdir()))}.txt")
        f.write_text(msg + "\n")
        self.git("add", "--", f.name)
        self.git("commit", "-q", "-m", msg)
        return self.git("rev-parse", "HEAD")


@pytest.fixture
def git_env(tmp_path, monkeypatch):
    """Isolate git and agent-ops from the operator's setup: no global git config or hooks, a scratch
    DB, scan roots that hold nothing, and a scratch cache."""
    gc = tmp_path / "gitconfig"
    gc.write_text("[user]\n\tname = Test\n\temail = test@example.invalid\n[init]\n\tdefaultBranch = main\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(gc))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("AGENT_OPS_DB", str(tmp_path / "ops.db"))
    (tmp_path / "roots").mkdir()
    monkeypatch.setenv("AGENT_OPS_SCAN_ROOTS", str(tmp_path / "roots"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    return tmp_path


@pytest.fixture
def repo(git_env):
    return _Repo(git_env)


@pytest.fixture
def run_hook(monkeypatch, capsys):
    """Run `agent-ops hook <name>` with a payload on stdin: returns (exit code, stdout, stderr)."""
    from agent_ops import cli

    def _run(name: str, payload) -> tuple[int, str, str]:
        capsys.readouterr()
        raw = payload if isinstance(payload, str) else _json.dumps(payload)
        monkeypatch.setattr(_sys, "stdin", _io.StringIO(raw))
        rc = cli.main(["hook", name])
        out = capsys.readouterr()
        return rc, out.out, out.err

    return _run
