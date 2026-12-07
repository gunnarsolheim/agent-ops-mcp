"""Resource registry: the names an operator expects agents to claim.

Resource names are free-form, so a typo used to be granted: `host-b-promethus`
claimed fine, and `status("host-b-prometheus")` still answered "free" for the
real one — the silent false-free this tool exists to prevent. With a
registry, claim() and status(<name>) refuse a name that isn't in it and
suggest the nearest registered one.

Config (TOML), re-read on every call so an edit applies at once:

    [resources.deploy-prod]
    description = "the production deploy"

An entry may also carry `guard`, regexes for the Bash commands that write to
it (see guard.py, the Claude Code PreToolUse claim guard):

    [resources.tia-bench]
    description = "TIA Portal + PLCs: import, compile, download"
    guard = ['\\b(?:powershell|pwsh)\\b[^|;&\\n]*?(?<![\\w-])(?:import|compile|download)[\\w-]*\\.ps1']

No file = no registry: any valid name is accepted, as before. A malformed
file is a refusal, never "accept everything" — the operator must fix it.
Only claim and status(<name>) consult it: renew, release and the journal
still work for a name that has since left the registry, so a claim can
always be let go.
"""
from __future__ import annotations

import difflib
import os
import re
import tomllib
from pathlib import Path
from typing import Optional


class ResourceConfigError(Exception):
    """The registry file is unusable. Shown to the caller verbatim."""


def default_resources_path() -> Path:
    env = os.environ.get("AGENT_OPS_RESOURCES")
    if env:
        return Path(env).expanduser()
    cfg = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(cfg) / "agent-ops" / "resources.toml"


def load_resources(path: str | Path | None = None) -> Optional[dict[str, str]]:
    """{name: description}, or None when there is no registry file."""
    from .lib import RESOURCE_RE  # same name rule as claims

    path = Path(path) if path is not None else default_resources_path()
    if not path.exists():
        return None
    try:
        data = tomllib.loads(path.read_text())
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ResourceConfigError(f"cannot read resource registry {path}: {exc}") from exc
    table = data.get("resources")
    if not isinstance(table, dict):
        raise ResourceConfigError(f"{path}: needs a [resources] table of named resources")
    out: dict[str, str] = {}
    for name, entry in table.items():
        if not RESOURCE_RE.match(name):
            raise ResourceConfigError(f"{path}: resources.{name}: name must be letters, digits, _ or -, 1-64 chars")
        if not isinstance(entry, dict):
            raise ResourceConfigError(f"{path}: resources.{name} must be a table")
        out[name] = str(entry.get("description", ""))
    return out


def unknown_resource_message(name: str, registry: dict[str, str], path: Path) -> str:
    near = difflib.get_close_matches(name, registry, n=1, cutoff=0.6)
    hint = f" Did you mean '{near[0]}'?" if near else ""
    known = ", ".join(sorted(registry)) or "none"
    return (f"'{name}' is not a registered resource.{hint} Known: {known}. "
            f"A new resource is added to {path} by the operator, not by the caller.")


def load_guards(path: str | Path | None = None) -> dict[str, list[re.Pattern]]:
    """{resource: [compiled guard regexes]} for the entries that have `guard`; {} without a registry.
    A guard that is not a list of strings, or does not compile, is a ResourceConfigError: a guard
    that silently matched nothing would read as protection that isn't there."""
    path = Path(path) if path is not None else default_resources_path()
    if load_resources(path) is None:
        return {}
    out: dict[str, list[re.Pattern]] = {}
    for name, entry in tomllib.loads(path.read_text())["resources"].items():
        pats = entry.get("guard")
        if pats is None:
            continue
        if not isinstance(pats, list) or not all(isinstance(p, str) and p for p in pats):
            raise ResourceConfigError(f"{path}: resources.{name}.guard must be a list of regex strings")
        try:
            out[name] = [re.compile(p, re.I) for p in pats]
        except re.error as exc:
            raise ResourceConfigError(f"{path}: resources.{name}.guard: {exc}") from exc
    return out
