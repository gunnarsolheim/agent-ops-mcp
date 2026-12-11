"""approx-check: a peer message must not carry placeholder or unmeasured approximate figures.

Why: in one session three wrong figures reached a peer and each needed a correction message: a
placeholder where a commit hash should have been ("<digits>-ish"), a size that was never measured
("~6.8 MB"; measuring gave 7.91 MB) and a count read off a glance ("~70"; `ls | wc -l` gave 86).
hash-check could not fire on any of them.

PreToolUse on SendMessage. BLOCKS (exit 2):
- a number with "-ish" glued on ("5254-ish");
- "~N", with or without a unit ("All candidates (~70)" put the noun first);
- "about / roughly / around / approx(imately) N" when N is followed by a unit or count noun (MB, files,
  candidates, s, min, %, px, lines, commits, …): "about 3 of them" or "around 2025" measure nothing;
- an approximate clock time ("~16:55", "≈ 12:35", "about 17:25", "ca. 09:30"), EVEN WITH the escape
  marker: a time can always be read exactly (a journal, a log, `date`). A peer once built and then
  retracted an analysis split at an approximate time that was 27 minutes off.
Not flagged: the same pattern right after "not " / "was " / "than ", or inside double quotes (a
retraction quoting the wrong figure); "≈" before a plain number (used for ratios and positions).
`[approx-ok]` in the text excuses the figures (not clock times): the author's statement that the
figure is a labelled estimate.

WARNS (the message is sent; the note is added as context):
- an absolute with no count in its sentence: "every <noun>", "only two <noun>", "always/never
  <verb>s", "nothing/nowhere …", "only for/in/on/from …". Two such claims once went to a user
  generalised from a partial read (the record said 1 of 4, and at least five, not two). A sentence with
  "N of M" or a hedge ("whether", "not sure", "inferred", "probably") is not flagged, nor is quoted text.
- a quoted phrase followed on the same line by a file citation (`` `FILE.md` L76 ``) whose file does not
  contain the phrase within 5 lines of the cited line. A peer was once told three files "still said"
  something that another session had rewritten hours before. The file is resolved against the cwd,
  then by unique name in `git ls-files`; one that cannot be found is skipped.
"""
from __future__ import annotations

import json
import os
import re
import subprocess

from ._hook import Verdict, allow, block, warn

NAME = "approx-check"
ESCAPE = "[approx-ok]"
UNITS = (r"(?:[KMG]i?B|files?|candidates?|tracks?|renders?|seeds?|images?|pictures?|s\b|secs?|seconds?"
         r"|min(?:utes?)?|%|px|lines?|commits?|loops?|songs?)")
ISH = re.compile(r"\b\d[\d.,]*-ish\b", re.I)
TILDE = re.compile(r"(?P<pre>\b\w+\s+\(?)?~\s?(?P<n>\d[\d.,]*)")
QUOTED = re.compile(r'"[^"\n]{0,80}"|“[^”\n]{0,80}”')
APPROX = re.compile(r"(?P<pre>\b\w+\s+)?(?:\babout\s+|\broughly\s+|\baround\s+|\bapprox(?:imately|\.)?\s*)"
                    r"(?P<n>\d[\d.,]*)\s*" + UNITS, re.I)
RETRACT = ("not ", "was ", "than ")
CLOCK = re.compile(r"(?P<pre>\b\w+\s+)?(?:~\s?|≈\s?|\b(?:about|around|roughly|approx(?:imately|\.)?|ca\.?)\s+)"
                   r"(?P<t>\d{1,2}:\d{2})\b", re.I)

SENT = re.compile(r"[^.!?\n]+[.!?\n]?")
COUNT = re.compile(r"\b\d[\d ,.]*\s+of\s+(?:the\s+)?\d", re.I)
EVERY = re.compile(r"\bevery\s+(?!time\b|day\b|week\b|hour\b|morning\b|evening\b|night\b|\d)[a-z][a-z-]+", re.I)
ONLY_N = re.compile(r"\bonly\s+(?:one|two|three|four|five|six|\d+)\s+[a-z]", re.I)
ALWAYS = re.compile(r"\b(?:always|never)\s+(?:is|are|was|were|has|have|had|does|did|[a-z]+(?:ed|es|s))\b", re.I)
NOTHING = re.compile(r"\b(?:nothing|nowhere)\b(?!\s+(?:else\s+)?(?:is\s+|was\s+)?"
                     r"(?:needed|required|to\b|from\s+you|more\b|changed\b))", re.I)
ONLY_PREP = re.compile(r"\bonly\s+(?:for|in|on|from)\s+[\w`*]", re.I)
HEDGED = re.compile(r"\b(?:whether|don't know|do not know|unknown|not sure|inferred|probably|maybe)\b", re.I)

CITE = re.compile(r"`([\w./~-]+\.(?:md|tsv|py|sh|txt|ps1))`\s*,?\s*L(\d+)")
PHRASE = re.compile(r'"([^"\n]{8,160})"|“([^”\n]{8,160})”')


def findings(text: str) -> list[str]:
    """Placeholder and unmeasured figures (excused by the escape marker)."""
    text = QUOTED.sub('""', text)
    out = [m.group(0) for m in ISH.finditer(text)]
    for m in list(APPROX.finditer(text)) + list(TILDE.finditer(text)):
        pre = (m.group("pre") or "").lower()
        if any(pre.endswith(r) for r in RETRACT):
            continue
        out.append(m.group(0).strip())
    return out


def clock_findings(text: str) -> list[str]:
    """Approximate clock times: flagged even with the escape marker."""
    text = QUOTED.sub('""', text)
    return [m.group(0).strip() for m in CLOCK.finditer(text)
            if not any((m.group("pre") or "").lower().endswith(r) for r in RETRACT)]


def quantifier_findings(text: str) -> list[str]:
    """Absolutes with no count in the same sentence. Warn-only."""
    text = QUOTED.sub('""', text)
    out = []
    for m in SENT.finditer(text):
        sent = m.group(0)
        if COUNT.search(sent) or HEDGED.search(sent):
            continue
        for rx in (EVERY, ONLY_N, ALWAYS, NOTHING, ONLY_PREP):
            h = rx.search(sent)
            if h:
                out.append(h.group(0).strip())
    return out


def _resolve(name: str, cwd: str) -> list[str]:
    q = os.path.expanduser(name) if name.startswith("~") else os.path.join(cwd or ".", name)
    if os.path.isfile(q):
        return [q]
    try:
        out = subprocess.run(["git", "-C", cwd or ".", "ls-files"], capture_output=True, text=True,
                             timeout=5).stdout.split("\n")
        cands = [os.path.join(cwd or ".", f) for f in out if f == name or f.endswith("/" + name)]
    except (OSError, subprocess.SubprocessError):
        cands = []
    return [c for c in cands if os.path.isfile(c)][:4]


def cite_findings(text: str, cwd: str) -> list[str]:
    """A quoted phrase followed, on the same line, by `file` L<n>: is the phrase in that file, near that
    line? Warn-only."""
    def norm(t: str) -> str:
        return re.sub(r"\s+", " ", t).strip().lower()

    out = []
    for line in text.split("\n"):
        cites = list(CITE.finditer(line))
        if not cites:
            continue
        for ph in PHRASE.finditer(line):
            phrase = ph.group(1) or ph.group(2)
            parts = [x for x in re.split(r"\s*(?:…|\.\.\.)\s*", phrase) if len(x) >= 8]
            if not parts:
                continue
            key = norm(max(parts, key=len))
            for c in cites:
                if c.start() < ph.end():
                    continue                     # the citation must come after the quote on the line
                files = _resolve(c.group(1), cwd)
                if not files:
                    continue
                ln, found, near, where = int(c.group(2)), False, False, 0
                for f in files:
                    try:
                        with open(f, errors="replace") as fh:
                            rows = fh.read().split("\n")
                    except OSError:
                        continue
                    hit = [i + 1 for i, r in enumerate(rows) if key in norm(r)]
                    if hit:
                        found = True
                        near = near or any(abs(h - ln) <= 5 for h in hit)
                        where = hit[0]
                if not found:
                    out.append('"%s" is not in %s' % (phrase[:50], c.group(1)))
                elif not near:
                    out.append('"%s" is in %s at L%d, not near L%d' % (phrase[:50], c.group(1), where, ln))
    return out


def check(data: dict) -> Verdict:
    if data.get("hook_event_name") != "PreToolUse":
        return allow()
    ti = data.get("tool_input") or {}
    msg = ti.get("message")
    text = msg if isinstance(msg, str) else json.dumps(msg or "")
    to = str(ti.get("to") or "a peer")
    clock = clock_findings(text)
    if clock:
        return block(f"{NAME}: the message to {to} gives an approximate clock time: "
                     + "; ".join(repr(c) for c in clock[:8]) + ". A time can always be read exactly "
                     f"(journalctl, the app log, date): write the exact time. {ESCAPE} does not cover clock times.")
    bad = [] if ESCAPE in text else findings(text)
    if bad:
        return block(f"{NAME}: the message to {to} carries placeholder/unmeasured figures: "
                     + "; ".join(repr(b) for b in bad[:8]) + ". Measure each (du -cb, ls | wc -l, "
                     "git log -1 --format=%h, sample counts) and write the exact number, or, if it really is "
                     f"an estimate, say so in the text and add {ESCAPE}.")
    quant = quantifier_findings(text)
    try:
        cites = cite_findings(text, data.get("cwd") or ".")
    except Exception:  # noqa: BLE001 — the citation check is advisory
        cites = []
    notes = []
    if quant:
        notes.append(f"{NAME} (warning only, the message is sent): absolute(s) with no count in the sentence: "
                     + "; ".join(repr(q) for q in quant[:6]) + '. If this is a measured fact give "N of M"; if it '
                     'was generalised from a partial read, soften it ("can", "in the cases read").')
    if cites:
        notes.append(f"{NAME} (warning only, the message is sent): a quoted phrase does not match the file cited "
                     "beside it: " + "; ".join(cites[:6]) + ". Re-read the file now and correct the message if it "
                     "was wrong.")
    return warn(" ".join(notes)) if notes else allow()


def main(stdin=None, stdout=None, stderr=None) -> int:
    from ._hook import run
    return run(NAME, check, stdin, stdout, stderr)
