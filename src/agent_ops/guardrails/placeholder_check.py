"""placeholder-check: a command block the user will paste must not contain a placeholder.

Why: a reply handed over two commands containing `APPID` with "use your application id in place of
APPID" in the prose. The user pasted them as written: a key file was renamed to `APPID.pem`, a config
file got `APP_ID=APPID`, the service answered 403, and it cost a round trip plus a fix. The rule this
enforces: ask for the value first, then send the finished command.

Stop hook. Scope: fenced code blocks in the reply whose language is empty or a command language
(bash, sh, shell, console, zsh, sql, text, txt, mysql, psql, shell-session), which is what a user copies
into a terminal. Program code (python, js, …) is not checked: `Map<String, Integer>` is not a
placeholder.

Flagged inside those blocks:
1. `<...>` with a space or hyphen inside, an ALL-CAPS name, or a typical noun: `<the password>`,
   `<app-id>`, `<APP_ID>`, `<password>`, `<host>`, `<url>`, `<...>`. Heredocs (`<<EOF`), redirects and
   `<file.h>` are not.
2. Named placeholders: YOUR_HOST, YOUR-HOST, CHANGEME, CHANGE_ME, REPLACE_ME, PLACEHOLDER, XXXX.
3. A token the PROSE tells the user to replace ("in place of `APPID`", "replace APPID", "instead of
   APPID", "where APPID is", "substitute APPID") that also appears in a command block: the case above,
   where APPID looks like a normal word.

`[placeholder-ok]` anywhere in the reply skips the check, for a value that must not come through chat
(a password the user generates), when the reply says so. Never blocks twice in a row
(`stop_hook_active`).
"""
from __future__ import annotations

import re

from ._hook import Verdict, allow, block, reply_text

NAME = "placeholder-check"
ESCAPE = "[placeholder-ok]"
CMD_LANGS = {"", "bash", "sh", "shell", "console", "zsh", "sql", "text", "txt", "mysql", "psql", "shell-session"}
FENCE = re.compile(r"^```[ \t]*([\w+-]*)[^\n]*\n(.*?)^```", re.M | re.S)
ANGLE = re.compile(r"(?<![<\w])<([^<>\n]{1,50})>(?!>)")
NOUNS = {"password", "pass", "passwd", "url", "host", "hostname", "id", "token", "key", "secret", "user", "username",
         "email", "ip", "port", "uuid", "value", "name", "path", "file", "dir", "branch", "commit", "hash", "date",
         "n", "x", "number", "pid", "domain", "repo", "account", "appid", "app_id", "app-id"}
NAMED = re.compile(r"\b(YOUR[_-][A-Z][A-Z0-9_-]*|CHANGE_?ME|REPLACE_?ME|PLACEHOLDER|X{4,})\b")
TOLD = re.compile(r"(?:in place of|replace|instead of|where|substitute)\s+`?([A-Za-z][\w.-]{2,40})`?", re.I)
STOPWORDS = {"the", "this", "that", "it", "them", "your", "a", "an"}


def angle_is_placeholder(inner: str) -> bool:
    s = inner.strip()
    if not s or s[0] in "/!?=-" or s.startswith("<"):
        return False
    if s in ("...", "…") or " " in s:
        return True
    if re.fullmatch(r"[A-Z][A-Z0-9_-]+", s):
        return True
    if re.fullmatch(r"[a-z]+(?:-[a-z]+)+", s):
        return True
    return s.lower() in NOUNS


def findings(text: str) -> list[str]:
    if ESCAPE in text:
        return []
    blocks = [(m.group(1).lower(), m.group(2)) for m in FENCE.finditer(text)]
    cmd = "\n".join(body for lang, body in blocks if lang in CMD_LANGS)
    if not cmd:
        return []
    prose = FENCE.sub("", text)
    out = [m.group(0) for m in ANGLE.finditer(cmd) if angle_is_placeholder(m.group(1))]
    out += [m.group(0) for m in NAMED.finditer(cmd)]
    for m in TOLD.finditer(prose):
        tok = m.group(1)
        if tok.lower() in STOPWORDS or len(tok) < 3:
            continue
        if re.search(r"(?<![\w-])" + re.escape(tok) + r"(?![\w-])", cmd):
            out.append(tok + " (the prose says to replace it)")
    return list(dict.fromkeys(out))


def check(data: dict) -> Verdict:
    if data.get("stop_hook_active"):
        return allow()
    text = reply_text(data)
    bad = findings(text) if text else []
    if not bad:
        return allow()
    return block(f"{NAME}: the reply hands the user command(s) with placeholder(s): " + "; ".join(bad[:8])
                 + ". A literal paste runs them as written. Ask for the value in one line and send the finished "
                 "command next turn, or put the variable on its own first line (APPID=...) so a literal paste "
                 "fails loudly. If the value must not come through chat (a password the user generates), say so "
                 f"in the reply and add {ESCAPE}.")


def main(stdin=None, stdout=None, stderr=None) -> int:
    from ._hook import run
    return run(NAME, check, stdin, stdout, stderr)
