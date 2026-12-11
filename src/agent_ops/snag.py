"""`agent-ops snag "<text>"` — append a snag (a problem noted while using the tool), refusing a duplicate.

A session once logged `claim --until 10m refused` as new although an earlier
entry already held it, and only found out by grep minutes later, after the
file had it. A written reminder to check first was not enough, so this is the
mechanical form: the words of the new snag are searched in the log first; a
line that shares enough of them is shown and the append is refused (exit 1)
unless the caller names it as a repeat (`--repeat 9`), which is then written
into the entry.
"""
from __future__ import annotations

import re
from datetime import date
from pathlib import Path

STOP = {"the", "that", "this", "with", "when", "then", "from", "into", "only", "also", "been", "were",
        "have", "than", "them", "they", "what", "which", "would", "could", "should", "after", "before",
        "and", "for", "not", "but", "was", "are", "its", "has", "one", "two", "all", "any", "now", "out",
        "off", "can", "did", "got", "get", "our", "you", "see", "how", "why", "who", "may", "use", "run",
        "set", "yes", "still", "same", "like", "says", "said", "here", "there", "again", "once",
        "agent", "ops", "session", "claude", "push", "hook", "snag", "check", "refused", "refusing"}


def words(text: str) -> list[str]:
    """Distinctive words: 3+ chars, lowercase, no stop words; option-like tokens (--until, =1) kept."""
    out = []
    for w in re.findall(r"--?[a-z][a-z0-9-]*|[A-Za-z0-9_][A-Za-z0-9_.+-]{2,}", text):
        w = w.lower()
        if w in STOP or w in out:
            continue
        out.append(w)
    return out


def entries(log: str) -> list[tuple[int, str]]:
    """(first line number, text) per entry: an indented line continues the entry above it."""
    out: list[tuple[int, str]] = []
    for n, line in enumerate(log.splitlines(), 1):
        if out and line[:1] in (" ", "\t") and line.strip():
            out[-1] = (out[-1][0], out[-1][1] + " " + line.strip())
        elif line.strip():
            out.append((n, line.strip()))
    return out


def find_similar(text: str, log: str, min_shared: int = 3, min_frac: float = 0.4) -> list[tuple[int, str]]:
    """(line number, entry text) of every log entry that looks like the same snag.

    Two bars, both required: at least min_shared distinctive words in common,
    AND those words are at least min_frac of the SHORTER side's distinctive
    words. The count alone gave false positives: a 20-word snag shared
    "every", "fixed", "none" with ten unrelated 40-150-word entries (15-20 %),
    while the real duplicate shared 57-86 %.
    """
    want = set(words(text))
    if len(want) < min_shared:
        min_shared = max(1, len(want))
    hits = []
    for n, e in entries(log):
        have = set(words(e))
        shared = len(want & have)
        if shared >= min_shared and shared >= min_frac * min(len(want), len(have)):
            hits.append((n, e))
    return hits


def snag(text: str, log_path: Path, owner: str, repeat: str | None = None, today: date | None = None) -> str:
    """Append the entry; returns the line written. Raises LookupError listing similar lines unless repeat is given."""
    log = log_path.read_text(encoding="utf-8") if log_path.exists() else ""
    hits = find_similar(text, log)
    if hits and repeat is None:
        shown = "\n".join(f"  {log_path.name}:{n}: {line.strip()[:140]}" for n, line in hits[:6])
        raise LookupError(f"REFUSING: {len(hits)} line(s) already say something like this:\n{shown}\n"
                          f"If it is the same snag again, say so: --repeat <snag number or date>; "
                          f"a repeat is worth logging (it shows the fix did not land), a duplicate is not.")
    d = (today or date.today()).isoformat()
    tag = f" — **repeat of {repeat}**" if repeat else ""
    entry = f"- **{d} ({owner}).** {text.strip()}{tag}\n"
    with log_path.open("a", encoding="utf-8") as fh:
        if log and not log.endswith("\n"):
            fh.write("\n")
        fh.write(entry)
    return entry.rstrip("\n")
