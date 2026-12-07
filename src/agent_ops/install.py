"""`agent-ops install-hooks <repo>`: put the push guard and the session stamp
into one clone, the way git will actually run them.

Why an installer (review from a WSL box, 2026-09-30): copying githooks/ by
hand into a tracked .githooks/ with core.hooksPath changes every clone of the
repo, including a colleague's. It also silently overwrites any hook already
there, and it keeps the `$HOME/src/agent-ops-mcp` default, which is wrong on
any other layout. A hook that can't find its install used to pass silently,
so a broken install looked like protection.

What it does:
- Target = the hooks directory git uses for this clone (`git rev-parse
  --git-path hooks`): .git/hooks, untracked, unless core.hooksPath says
  otherwise. `--tracked` sets core.hooksPath=.githooks first (the repo's own
  choice, shared by every clone).
- Writes pre-push and prepare-commit-msg from this checkout's githooks/, with
  this checkout's absolute path baked in as the AGENT_OPS_HOME default — except
  with `--tracked`, where the shared hooks keep the `$HOME/.local/share/agent-ops/current`
  default (2026-12-07); `--home` then only serves this install's checks.
- An existing hook that isn't ours (no "agent-ops-hook" marker) is never
  overwritten: refuse, or with `--chain` move it to <name>.local, which our
  hook runs first (a failure there still stops the commit or push).
- `--trailer full|id|off` sets `git config agentops.trailer` for this clone.
- Verifies: the venv imports agent_ops, and git resolves the hooks we wrote.

Pinned (winbox review 2, 2026-09-30): hooks used to run this checkout's live
working tree, so a `git pull` here, or a half-edited script, changed what every
repo's hooks ran at once. Together with a crash reading as a refusal, one bad
edit could block pushes everywhere. Now `install-hooks` bakes in
~/.local/share/agent-ops/current, a symlink to releases/<sha>/: an exported
commit, never a working tree. `agent-ops pin [ref]` exports a commit,
smoke-tests it (byte-compiles, imports agent_ops from the release, bash -n on
the hooks), and only then flips the symlink atomically. The release gets a venv of its
own (`_release_venv`: the checkout venv's interpreter and dependencies, its own
src first, no editable install), so `current/.venv/bin/python -m agent_ops.cli`,
`current/.venv/bin/agent-ops` and `agent-ops-mcp` run the release with or without
the hooks' PYTHONPATH. Old releases stay on
disk: `agent-ops pin <old sha>` rolls back.

Visible moves (winbox review 3): `current` is per user, so one `pin` moves the hooks of every
clone on the machine at once. install-hooks records each clone it points at `current` in
~/.local/share/agent-ops/clones; pin lists the ones whose hooks still bake in `current`, and the
CLI journals the move as agent-ops-pin.
"""
from __future__ import annotations

import io
import os
import re
import shutil
import subprocess
import tarfile
from pathlib import Path

HOOKS = ("pre-push", "prepare-commit-msg")
MARKER = "agent-ops-hook"
DEFAULT_HOME_LINE = "AO=${AGENT_OPS_HOME:-$HOME/.local/share/agent-ops/current}"


def live_root() -> Path:
    return Path(os.environ.get("AGENT_OPS_LIVE") or Path.home() / ".local/share/agent-ops")


def current() -> Path:
    """What the hooks run: a symlink to one exported release."""
    return live_root() / "current"


def _clones_file() -> Path:
    return live_root() / "clones"


def _remember_clone(top: Path) -> None:
    f = _clones_file()
    known = f.read_text().splitlines() if f.exists() else []
    if str(top) not in known:
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("".join(f"{k}\n" for k in [*known, str(top)]))


def clones_on_current() -> list[str]:
    """The recorded clones whose installed hooks still run `current` (a clone may be gone, or re-installed
    with another AGENT_OPS_HOME: those are left out)."""
    f = _clones_file()
    lines = (f"AO=${{AGENT_OPS_HOME:-{current()}}}", DEFAULT_HOME_LINE)   # baked in, or a tracked copy's default
    out = []
    for top in (f.read_text().splitlines() if f.exists() else []):
        p = subprocess.run(["git", "-C", top, "rev-parse", "--git-path", "hooks"], capture_output=True, text=True)
        if p.returncode != 0:
            continue
        hooks = Path(p.stdout.strip())
        hooks = hooks if hooks.is_absolute() else Path(top) / hooks
        try:
            if any(l in (hooks / h).read_text(errors="replace") for h in HOOKS for l in lines):
                out.append(top)
        except OSError:
            continue
    return out


_AO_LINE = re.compile(r"^AO=\$\{AGENT_OPS_HOME:-[^}]*\}", re.M)   # the rest of the line (a comment) is kept


def hook_body_differs(installed: str, release: str) -> int:
    """How many lines an installed hook differs from the release's hook, ignoring the baked
    `AO=${AGENT_OPS_HOME:-…}` line (install_hooks rewrites that one). 0 = same body."""
    import difflib
    a = _AO_LINE.sub("AO=", installed).splitlines()
    b = _AO_LINE.sub("AO=", release).splitlines()
    return sum(1 for l in difflib.ndiff(a, b) if l[:1] in "+-")


def _hooks_dir(top: str | Path) -> Path | None:
    p = subprocess.run(["git", "-C", str(top), "rev-parse", "--git-path", "hooks"], capture_output=True, text=True)
    if p.returncode != 0:
        return None
    hooks = Path(p.stdout.strip())
    return hooks if hooks.is_absolute() else Path(top) / hooks


def hook_bodies_vs_release(top: str | Path, release: Path) -> list[tuple[str, int | None]]:
    """(hook name, diff lines or None when unreadable) for each installed hook of one clone against
    `release/githooks/<name>`. 2026-10-19: 4 clones ran an 85-line pre-v2 pre-push for 6 days while
    `doctor` said all 7 ran `current` — it checked which release the hook pointed at, not the body."""
    hooks = _hooks_dir(top)
    out = []
    for name in HOOKS:
        try:
            installed = (hooks / name).read_text(errors="replace") if hooks else None
            rel = (release / "githooks" / name).read_text(errors="replace")
        except OSError:
            out.append((name, None))
            continue
        out.append((name, None if installed is None else hook_body_differs(installed, rel)))
    return out


def _smoke(d: Path) -> None:
    """A release must at least compile, import itself, and have parseable hooks."""
    for f in [*(d / "scripts").glob("*.py"), *(d / "src" / "agent_ops").glob("*.py")]:
        try:
            compile(f.read_bytes(), str(f), "exec")               # parse only, writes nothing
        except (SyntaxError, ValueError) as exc:
            raise InstallError(f"release {d.name} does not compile: {f.name}: {exc}") from None
    # No PYTHONPATH: the release's own venv must find its src (and the deps) by itself, so that
    # `.venv/bin/python -m agent_ops.cli`, `.venv/bin/agent-ops` and the MCP server run the release.
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    p = subprocess.run([str(d / ".venv" / "bin" / "python"), "-c",
                        "import agent_ops, agent_ops.cli, agent_ops.server; print(agent_ops.__file__)"],
                       capture_output=True, text=True, env=env)
    if p.returncode != 0 or not p.stdout.strip().startswith(str(d / "src")):
        raise InstallError(f"release {d.name} does not import its own agent_ops: {(p.stderr or p.stdout).strip()[-200:]}")
    for name in ("agent-ops", "agent-ops-mcp"):
        if not os.access(d / ".venv" / "bin" / name, os.X_OK):
            raise InstallError(f"release {d.name}: .venv/bin/{name} missing")
    for name in HOOKS:
        h = d / "githooks" / name
        if not h.exists() or subprocess.run(["bash", "-n", str(h)], capture_output=True).returncode != 0:
            raise InstallError(f"release {d.name}: githooks/{name} missing or not valid bash")


def _release_venv(rel: Path, root: Path) -> None:
    """Give the release a venv of its own: the checkout venv's interpreter and pyvenv.cfg, one .pth that puts
    rel/src first and then the checkout venv's site-packages (the dependencies), and console scripts whose
    shebang is this venv's python. No editable install, so nothing in it resolves to the checkout.

    2026-10-13: the release used to share the checkout's venv through a symlink, and that venv's editable
    .pth points at the checkout's src; `current/.venv/bin/agent-ops` (and an .mcp.json launching
    `agent-ops-mcp` from it) therefore ran the checkout, and only the hooks' PYTHONPATH form was pinned."""
    src_venv = root / ".venv"
    py = src_venv / "bin" / "python"
    base = os.readlink(py) if py.is_symlink() else str(py)
    if not os.path.isabs(base):
        base = str((py.parent / base).resolve())
    lib = next((src_venv / "lib").glob("python3*"))
    v = rel / ".venv"
    if v.is_symlink():
        v.unlink()
    elif v.exists():
        shutil.rmtree(v)
    (v / "bin").mkdir(parents=True)
    site = v / "lib" / lib.name / "site-packages"
    site.mkdir(parents=True)
    shutil.copy(src_venv / "pyvenv.cfg", v / "pyvenv.cfg")
    (v / "bin" / "python").symlink_to(base)
    (v / "bin" / "python3").symlink_to("python")
    (site / "agent_ops_release.pth").write_text(f"{rel / 'src'}\n{lib / 'site-packages'}\n")
    for name, mod in (("agent-ops", "agent_ops.cli"), ("agent-ops-mcp", "agent_ops.server")):
        script = v / "bin" / name
        script.write_text(f"#!{v / 'bin' / 'python'}\nimport sys\nfrom {mod} import main\nsys.exit(main())\n")
        script.chmod(0o755)


def pin(ref: str = "HEAD", root: Path | None = None) -> list[str]:
    """Export `ref` of this checkout as a release, smoke-test it, then point `current` at it."""
    root = root or checkout_root()
    sha = _git(root, "rev-parse", "--verify", f"{ref}^{{commit}}")
    subject = _git(root, "log", "-1", "--format=%s", sha)
    if not (root / ".venv" / "bin" / "python").exists():
        raise InstallError(f"{root}/.venv missing: create it first (python3 -m venv .venv && .venv/bin/pip install -e .)")
    rel = live_root() / "releases" / sha[:12]
    if not rel.exists():
        tmp = rel.with_name(rel.name + ".tmp")
        shutil.rmtree(tmp, ignore_errors=True)
        tmp.mkdir(parents=True)
        data = subprocess.run(["git", "-C", str(root), "archive", sha], capture_output=True, check=True).stdout
        with tarfile.open(fileobj=io.BytesIO(data)) as t:
            t.extractall(tmp, filter="data")
        tmp.rename(rel)                     # the venv bakes in the final path, so build it in place
        try:
            _release_venv(rel, root)
            _smoke(rel)
        except (InstallError, OSError):
            shutil.rmtree(rel, ignore_errors=True)
            raise
    else:
        if (rel / ".venv").is_symlink():   # a release exported before 2026-10-13 shared the checkout venv
            _release_venv(rel, root)
        _smoke(rel)
    cur = current()
    old = Path(os.readlink(cur)).name if cur.is_symlink() else None
    link = cur.with_name(".current.tmp")
    if link.is_symlink() or link.exists():
        link.unlink()
    link.symlink_to(rel)
    os.replace(link, cur)                                     # atomic: a hook sees the old or the new release
    users = clones_on_current()
    out = [f"pinned {cur} → {sha[:12]} ({subject})" + (f", was {old}" if old and old != sha[:12] else ""),
           f"this moves the hooks of {len(users)} recorded clone(s)" + (": " + ", ".join(users) if users else "")]
    # A pin moves what `current` points at, not the per-clone hook copies: those are written once by
    # install-hooks (tracked .githooks/ copies are synced by commit). Say when they went stale (2026-10-19).
    if old and old != sha[:12]:
        prev = live_root() / "releases" / old
        if not (prev / "githooks").is_dir():
            out.append(f"hook bodies: previous release {old} is not on disk, cannot compare; "
                       "re-run `agent-ops install-hooks` in each clone if githooks/ changed")
        else:
            changed = [h for h in HOOKS if hook_body_differs((prev / "githooks" / h).read_text(errors="replace"),
                                                             (rel / "githooks" / h).read_text(errors="replace"))]
            if changed:
                out.append(f"hook bodies changed ({', '.join(changed)}): re-run `agent-ops install-hooks` in: "
                           + (", ".join(users) if users else "(no recorded clone)"))
            else:
                out.append("hook bodies unchanged")
    return out


def release_lag(root: Path | None = None) -> str | None:
    """One line when the pinned release is behind this checkout's HEAD, else None.
    2026-10-12: a WSL box ran a release 15 commits behind for 12 days; its review then asked for
    features (consent, override reasons) that already existed."""
    cur = current()
    if not cur.is_symlink():
        return None
    pinned = Path(os.readlink(cur)).name
    root = root or checkout_or_recorded_clone()
    try:
        # Only commits that change what a release runs: DOGFOOD/PLAN commits don't make a pin stale.
        behind = int(_git(root, "rev-list", "--count", f"{pinned}..HEAD", "--", "src", "scripts", "githooks", "pyproject.toml"))
        days = (int(_git(root, "log", "-1", "--format=%ct", "HEAD")) - int(_git(root, "log", "-1", "--format=%ct", pinned))) / 86400
    except (InstallError, ValueError, subprocess.CalledProcessError):
        return f"pinned release {pinned}: not in this checkout's history (another machine's pin?)"
    if behind == 0:
        return None
    return (f"pinned release {pinned} is {behind} code commit(s) / {days:.0f} day(s) behind this checkout's HEAD: "
            "the hooks run the old code until `agent-ops pin`")


def _scan_roots() -> list[Path]:
    env = os.environ.get("AGENT_OPS_SCAN_ROOTS")
    return [Path(p).expanduser() for p in env.split(":")] if env else [Path.home() / "src"]


def doctor(root: Path | None = None) -> list[str]:
    """What works here, one line each; lines that need action start with WARN."""
    from .db import default_db_path
    out = [f"db: {default_db_path()}"]
    cur = current()
    out.append(f"current: {os.readlink(cur) if cur.is_symlink() else 'not pinned (no ' + str(cur) + ')'}")
    try:
        lag = release_lag(root)
    except InstallError as exc:
        lag = f"no checkout to compare with ({exc})"
    out.append(("WARN " + lag) if lag else "pinned release: no code commits since it in this checkout")
    listed = set(_clones_file().read_text().splitlines()) if _clones_file().exists() else set()
    on_current = set(clones_on_current())
    out.append(f"clones listed {len(listed)}, of which running `current` {len(on_current)}")
    # Pointing at `current` is not running its hooks: compare each installed hook body with the release's.
    if cur.is_symlink() and (cur / "githooks").is_dir():
        same = 0
        for top in sorted(listed):
            parts, stale = [], []
            for name, n in hook_bodies_vs_release(top, cur):
                if n is None:
                    stale.append(f"{name} unreadable")
                elif n:
                    stale.append(f"{name} differs from the release ({n} lines)")
                else:
                    parts.append(f"{name} = release")
            if stale:
                out.append(f"WARN hooks: {top}: {', '.join(stale)} — re-run `agent-ops install-hooks {top}`")
            else:
                same += 1
                out.append(f"hooks: {top}: {', '.join(parts)}")
        out.append(f"hook bodies equal to the release: {same} of {len(listed)} listed clone(s)")
    # Clones whose hooks run `current` but are not on the list (installed before the list existed,
    # 30.09; collection on WSL, review 2026-10-12): a `pin` moves them without naming them.
    lines = (f"AO=${{AGENT_OPS_HOME:-{cur}}}", DEFAULT_HOME_LINE)
    for base in _scan_roots():
        for gitdir in sorted(base.glob("*/.git")):
            top = gitdir.parent
            if str(top) in listed:
                continue
            p = subprocess.run(["git", "-C", str(top), "rev-parse", "--git-path", "hooks"], capture_output=True, text=True)
            if p.returncode != 0:
                continue
            hooks = Path(p.stdout.strip())
            hooks = hooks if hooks.is_absolute() else top / hooks
            try:
                if any(l in (hooks / h).read_text(errors="replace") for h in HOOKS for l in lines):
                    out.append(f"WARN {top}: its hooks run `current` but it is not in {_clones_file()}; "
                               f"`agent-ops install-hooks {top}` records it (a pin would move it unnamed)")
            except OSError:
                continue
    return out


class InstallError(Exception):
    pass


def checkout_root() -> Path:
    """The agent-ops-mcp checkout this code runs from (an editable install)."""
    root = Path(__file__).resolve().parents[2]
    if not (root / "githooks").is_dir() or not (root / "scripts").is_dir():
        raise InstallError(f"no githooks/ and scripts/ next to {root}: install-hooks runs from an "
                           "agent-ops-mcp git checkout (pip install -e .), not from a wheel")
    if not (root / ".git").exists():
        # An exported release has githooks/ and scripts/ but no .git (2026-10-13: doctor run through
        # `current` called the pin "not in this checkout's history" because git failed in the release dir).
        # WSL 2026-11-03: the refusal named the problem but not the way out.
        raise InstallError(f"{root} is an exported release, not a git checkout; run it from the agent-ops-mcp "
                           "checkout's CLI instead, e.g. ~/src/agent-ops-mcp/.venv/bin/agent-ops pin <ref>")
    return root


def checkout_or_recorded_clone() -> Path:
    """The checkout this code runs from, or, when it runs from an exported release (the hooks' python),
    the agent-ops-mcp clone recorded in the clone list. InstallError when there is neither."""
    try:
        return checkout_root()
    except InstallError as exc:
        for line in (_clones_file().read_text().splitlines() if _clones_file().exists() else []):
            top = Path(line.strip())
            if top.name == "agent-ops-mcp" and (top / ".git").exists() and (top / "githooks").is_dir():
                return top
        raise InstallError(f"{exc}; no agent-ops-mcp clone in {_clones_file()} to compare with") from exc


def _git(repo: Path, *args: str) -> str:
    p = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    if p.returncode != 0:
        raise InstallError(f"git {' '.join(args)}: {p.stderr.strip()}")
    return p.stdout.strip()


def install_hooks(repo: str | Path, *, tracked: bool = False, chain: bool = False,
                  trailer: str | None = None, home: Path | None = None) -> list[str]:
    """Install into one clone; returns the lines to show. Raises InstallError."""
    repo = Path(repo).resolve()
    top = Path(_git(repo, "rev-parse", "--show-toplevel"))
    pinned = home is None                                     # default: the pinned release, never a working tree
    home = current() if pinned else Path(home).resolve()      # `current` itself is baked in, not its target
    pre = []
    if pinned and not home.exists():
        pre = pin("HEAD")
    venv_py = home / ".venv" / "bin" / "python"
    if not venv_py.exists():
        raise InstallError(f"{venv_py} missing: create it first (python3 -m venv .venv && .venv/bin/pip install -e .)")
    if trailer not in (None, "full", "id", "off"):
        raise InstallError(f"--trailer must be full, id or off, not {trailer!r}")

    if tracked:
        _git(top, "config", "core.hooksPath", ".githooks")
    hooks_dir = Path(_git(top, "rev-parse", "--git-path", "hooks"))
    if not hooks_dir.is_absolute():
        hooks_dir = top / hooks_dir
    hooks_dir.mkdir(parents=True, exist_ok=True)

    # Decide everything before writing anything: a refusal leaves the clone untouched.
    plan = []
    for name in HOOKS:
        dest = hooks_dir / name
        if dest.exists() and MARKER not in dest.read_text(errors="replace"):
            if not chain:
                raise InstallError(f"{dest} exists and is not an agent-ops hook: not overwriting it. "
                                   f"Re-run with --chain to keep it as {name}.local (run first), or remove it.")
            if (hooks_dir / f"{name}.local").exists():
                raise InstallError(f"{dest} and {name}.local both exist: resolve that by hand")
            plan.append((name, dest, True))
        else:
            plan.append((name, dest, False))

    out = list(pre)
    if tracked and not pinned:
        out.append(f"note: --tracked hooks keep the $HOME default ({DEFAULT_HOME_LINE}); --home {home} is used "
                   "for this install's checks only")
    for name, dest, move in plan:
        if move:
            dest.rename(hooks_dir / f"{name}.local")
            out.append(f"kept your {name} as {name}.local (runs first)")
        text = (home / "githooks" / name).read_text()
        # Any AO=${AGENT_OPS_HOME:-…} line: an older release has the old $HOME/src default.
        # A tracked .githooks/ is shared by every clone (and every user): keep the $HOME-relative default there,
        # never this machine's absolute path (WSL review 2026-12-07: /home/user/... landed in webrepo' tracked hooks).
        ao_line = DEFAULT_HOME_LINE if tracked else f"AO=${{AGENT_OPS_HOME:-{home}}}"
        text, n = re.subn(r"^AO=\$\{AGENT_OPS_HOME:-[^}]*\}", lambda _: ao_line, text, count=1, flags=re.M)
        if not n:
            raise InstallError(f"githooks/{name} has no AGENT_OPS_HOME default line to fill in")
        dest.write_text(text)
        dest.chmod(0o755)
        out.append(f"installed {dest}")

    if trailer:
        _git(top, "config", "agentops.trailer", trailer)
    out.append(f"commit stamp: {_git_config(top, 'agentops.trailer') or 'full'} "
               "(git config agentops.trailer full|id|off)")

    # Verify the effect, not the action.
    p = subprocess.run([str(venv_py), "-c", "import agent_ops"], capture_output=True, text=True)
    if p.returncode != 0:
        raise InstallError(f"{venv_py} cannot import agent_ops: {p.stderr.strip()[-200:]}")
    resolved = Path(_git(top, "rev-parse", "--git-path", "hooks"))
    resolved = resolved if resolved.is_absolute() else top / resolved
    for name in HOOKS:
        if not os.access(resolved / name, os.X_OK):
            raise InstallError(f"git will not run {resolved / name}")
    out.append(f"verified: git runs the hooks in {resolved}, and {venv_py} imports agent_ops")
    if pinned:
        _remember_clone(top)
        out.append(f"hooks run {home} → {Path(os.readlink(home)).name}; move it with `agent-ops pin [ref]` "
                   "(that moves every clone on it)")
    return out


def _git_config(repo: Path, key: str) -> str:
    p = subprocess.run(["git", "-C", str(repo), "config", "--get", key], capture_output=True, text=True)
    return p.stdout.strip()
