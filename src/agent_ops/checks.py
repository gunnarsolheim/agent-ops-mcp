"""Health-check registry: `check(name)` runs a REGISTERED command and returns a
fresh, timestamped answer — never a cached one.

Two rules carried over from botrepo's `/doctor` ("ask a command before
believing a document") and `alive.py` ("an unanswered probe is UNKNOWN,
never DOWN"):

- The caller names a check; it never supplies a command. Commands live in a
  config file the operator owns, so an agent cannot turn `check()` into
  arbitrary shell. Commands run as an argv list, without a shell.
- A check that could not give an answer (timeout, missing binary, killed by
  a signal) is UNKNOWN. It is never reported as OK, and never as FAIL
  either — FAIL means the command ran and said no. A broken registry is a
  refusal (the operator must fix it), never a pass.

Config (TOML), re-read on every call so an edit applies at once:

    [checks.dash]
    command = ["curl", "-fsS", "--max-time", "5", "http://host-b:5001/health"]
    timeout = 10          # seconds, default 30
    description = "dash answers HTTP"
    unknown_exit_codes = [255]   # optional: exits that mean "no answer", not FAIL

`unknown_exit_codes` is for commands that already say "can't tell" with an
exit code: a script's own UNKNOWN (Nagios uses 3, some use 2), or 255 from
`ssh` when the remote host is unreachable. Without it those read as FAIL.
Exit 0 can't be listed — it is always OK.

A check can take ONE argument, when the operator allows it (2026-09-30: one
registered check per block, repo or job size doesn't scale):

    [checks.box-mem]
    command = ["/usr/local/bin/mem-fits", "--need", "{arg}"]
    arg_pattern = "[0-9]{1,5}[MG]"      # full match
    [checks.dirty]
    command = ["…/dirty_by_session.py", "{arg}"]
    args = ["/home/me/src/repo-a", "/home/me/src/repo-b"]   # an allow-list

The value replaces the `{arg}` element(s) of the argv, as one whole argument:
never split, never shell-parsed. It must be in `args` or fully match
`arg_pattern`, must not start with "-" (it could be read as an option), and
is at most 200 printable characters. A check without `args`/`arg_pattern`
refuses an argument; one with them requires it. Every answer is journaled
with its argument, so the history shows which item was checked when.
"""
from __future__ import annotations

import os
import re
import shlex
import signal
import subprocess
import time
import tomllib
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

OUTPUT_TAIL_CHARS = 2000
ARG_PLACEHOLDER = "{arg}"
MAX_ARG_CHARS = 200
DEFAULT_TIMEOUT = 30.0
MAX_TIMEOUT = 600.0


class CheckConfigError(Exception):
    """The registry or one entry is unusable. Shown to the caller verbatim."""


@dataclass
class CheckSpec:
    name: str
    argv: list[str]
    timeout: float
    description: str
    unknown_exit_codes: frozenset[int] = frozenset()
    args: Optional[tuple[str, ...]] = None       # allow-list for {arg}
    arg_pattern: Optional[str] = None            # or: a regex it must fully match

    @property
    def takes_arg(self) -> bool:
        return self.args is not None or self.arg_pattern is not None

    def arg_rule(self) -> str:
        parts = []
        if self.args is not None:
            parts.append("one of: " + ", ".join(self.args))
        if self.arg_pattern is not None:
            parts.append(f"matching /{self.arg_pattern}/")
        return " or ".join(parts)

    def bind(self, arg: Optional[str]) -> list[str]:
        """The argv to run, with {arg} filled in. Raises CheckConfigError
        (shown verbatim) when the argument is missing, unexpected or not allowed."""
        if not self.takes_arg:
            if arg is not None:
                raise CheckConfigError(f"check '{self.name}' takes no argument")
            return list(self.argv)
        if arg is None:
            raise CheckConfigError(f"check '{self.name}' needs an argument, {self.arg_rule()}")
        if (not arg or len(arg) > MAX_ARG_CHARS or arg.startswith("-")
                or not arg.isprintable()):
            raise CheckConfigError(f"argument {arg!r} refused: 1-{MAX_ARG_CHARS} printable characters, not starting with '-'")
        allowed = (self.args is not None and arg in self.args) or (
            self.arg_pattern is not None and re.fullmatch(self.arg_pattern, arg) is not None)
        if not allowed:
            raise CheckConfigError(f"argument {arg!r} is not allowed for check '{self.name}' — {self.arg_rule()}")
        return [arg if a == ARG_PLACEHOLDER else a for a in self.argv]


@dataclass
class CheckResult:
    name: str
    state: str                  # "OK" | "FAIL" | "UNKNOWN"
    checked_at: str             # ISO 8601 UTC, when the command was started
    duration_s: float
    exit_code: Optional[int]    # None when the command never produced one
    reason: str                 # one line: why this state
    output: str                 # tail of combined stdout+stderr

    def summary(self) -> str:
        code = "" if self.exit_code is None else f"exit {self.exit_code}, "
        return f"{self.name}: {self.state} ({code}{self.duration_s:.1f}s, checked {self.checked_at}) — {self.reason}"


def default_checks_path() -> Path:
    env = os.environ.get("AGENT_OPS_CHECKS")
    if env:
        return Path(env).expanduser()
    cfg = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(cfg) / "agent-ops" / "checks.toml"


def load_registry(path: str | Path | None = None) -> dict[str, CheckSpec]:
    """Parse and validate the whole registry. A missing file is an empty
    registry; a malformed one raises — a half-read registry could silently
    drop the one check someone relies on."""
    from .lib import RESOURCE_RE  # same name rule as resources

    path = Path(path) if path is not None else default_checks_path()
    if not path.exists():
        return {}
    try:
        data = tomllib.loads(path.read_text())
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise CheckConfigError(f"cannot read check registry {path}: {exc}") from exc

    table = data.get("checks", {})
    if not isinstance(table, dict):
        raise CheckConfigError(f"{path}: [checks] must be a table of named checks")

    specs: dict[str, CheckSpec] = {}
    for name, entry in table.items():
        where = f"{path}: checks.{name}"
        if not RESOURCE_RE.match(name):
            raise CheckConfigError(f"{where}: name must be letters, digits, _ or -, 1-64 chars")
        if not isinstance(entry, dict):
            raise CheckConfigError(f"{where}: must be a table")
        command = entry.get("command")
        if isinstance(command, str):
            argv = shlex.split(command)
        elif isinstance(command, list) and all(isinstance(a, str) for a in command):
            argv = list(command)
        else:
            raise CheckConfigError(f"{where}: command must be a list of strings (or one string, split like a shell would, but run without one)")
        if not argv:
            raise CheckConfigError(f"{where}: command is empty")
        timeout = entry.get("timeout", DEFAULT_TIMEOUT)
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 0 < timeout <= MAX_TIMEOUT:
            raise CheckConfigError(f"{where}: timeout must be a number of seconds in (0, {MAX_TIMEOUT:g}]")
        unknown = entry.get("unknown_exit_codes", [])
        if not isinstance(unknown, list) or not all(
            isinstance(c, int) and not isinstance(c, bool) and 1 <= c <= 255 for c in unknown
        ):
            raise CheckConfigError(f"{where}: unknown_exit_codes must be a list of exit codes 1-255 (0 is always OK)")
        args = entry.get("args")
        if args is not None and (not isinstance(args, list) or not args
                                 or not all(isinstance(a, str) and a for a in args)):
            raise CheckConfigError(f"{where}: args must be a non-empty list of strings")
        pattern = entry.get("arg_pattern")
        if pattern is not None:
            if not isinstance(pattern, str) or not pattern:
                raise CheckConfigError(f"{where}: arg_pattern must be a regex string")
            try:
                re.compile(pattern)
            except re.error as exc:
                raise CheckConfigError(f"{where}: arg_pattern is not a valid regex: {exc}") from exc
        takes = args is not None or pattern is not None
        embedded = [a for a in argv if ARG_PLACEHOLDER in a and a != ARG_PLACEHOLDER]
        if embedded:
            raise CheckConfigError(f"{where}: {ARG_PLACEHOLDER} must be a whole argv element, not embedded in "
                                   f"{embedded[0]!r}: write [\"--block\", \"{ARG_PLACEHOLDER}\"], not [\"--block={ARG_PLACEHOLDER}\"]")
        if takes and ARG_PLACEHOLDER not in argv:
            raise CheckConfigError(f"{where}: args/arg_pattern given but the command has no {ARG_PLACEHOLDER} element")
        if not takes and ARG_PLACEHOLDER in argv:
            raise CheckConfigError(f"{where}: the command has {ARG_PLACEHOLDER} but no args/arg_pattern to allow values")
        specs[name] = CheckSpec(name, argv, float(timeout), str(entry.get("description", "")), frozenset(unknown),
                                tuple(args) if args is not None else None, pattern)
    return specs


def _tail(text: str) -> str:
    text = text.strip()
    return text if len(text) <= OUTPUT_TAIL_CHARS else "…" + text[-OUTPUT_TAIL_CHARS:]


def run_check(spec: CheckSpec, arg: Optional[str] = None) -> CheckResult:
    """Run one check now. Never raises for a failing or hung command — that
    is a result (FAIL / UNKNOWN), not an error. A refused argument raises
    CheckConfigError before anything runs."""
    argv = spec.bind(arg)
    label = spec.name if arg is None else f"{spec.name}({arg})"
    started = datetime.now(timezone.utc)
    t0 = time.monotonic()

    def result(state: str, reason: str, exit_code: Optional[int] = None, output: str = "") -> CheckResult:
        return CheckResult(label, state, started.isoformat(), time.monotonic() - t0, exit_code, reason, _tail(output))

    try:
        # Own process group, so a timeout can kill grandchildren too — a
        # surviving grandchild holding the pipe open would hang communicate().
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
            start_new_session=True,
        )
    except OSError as exc:  # not found, not executable, ...
        return result("UNKNOWN", f"could not start {argv[0]!r}: {exc.strerror or exc}")

    try:
        output, _ = proc.communicate(timeout=spec.timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        output, _ = proc.communicate()
        return result("UNKNOWN", f"no answer within {spec.timeout:g}s (killed)", output=output or "")

    if proc.returncode < 0:
        return result("UNKNOWN", f"killed by signal {-proc.returncode}", output=output)
    if proc.returncode == 0:
        return result("OK", "command succeeded", 0, output)
    if proc.returncode in spec.unknown_exit_codes:
        return result("UNKNOWN", f"command exited {proc.returncode}, listed as no-answer", proc.returncode, output)
    return result("FAIL", f"command exited {proc.returncode}", proc.returncode, output)
