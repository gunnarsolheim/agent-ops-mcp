"""bash-guard: risky shell habits of an AI agent, caught in the Bash command before it runs.

PreToolUse on Bash. Each rule is a pattern over the command text, written after the habit cost a real
session something: a refused push read as a success, a killed shell, another session's staged work
unstaged, a count read off a truncated listing, a local time written down as UTC. Rules come in two
kinds:

- BLOCK (exit 2, reason on stderr): the first matching rule refuses the call. Claude Code then runs
  NOTHING of the command, not the parts before or after the blocked step, and the message says so,
  because a session that does not know this reports the other steps as done.
- WARN (exit 0, `additionalContext`): the call runs, and the model gets a note it should act on before
  it reports a result. All matching warnings are joined.

Every rule is pattern-shaped and advisory: it reads the command's text, not what the shell will do.
See docs/GUARDRAILS.md for what passes each one.
"""
from __future__ import annotations

import os
import re
import socket
import subprocess
from collections.abc import Callable
from pathlib import Path

from ._hook import Verdict, allow, block, git, warn

NAME = "bash-guard"
NOT_RUN = (f"{NAME}: WHOLE COMMAND NOT RUN (nothing in this Bash call executed, not even the parts before or "
           "after the blocked step; re-run those separately). ")

# A command boundary: start of a line, an operator, a subshell, a backtick, or whitespace.
B = r"(?:^|[;&|(`\s])"
UTC_TZ = r"TZ=(?:UTC|Etc/UTC|UTC0|GMT)"


def _s(pattern: str, cmd: str, flags: int = 0) -> re.Match | None:
    return re.search(pattern, cmd, re.M | flags)


# --- BLOCK rules: (command, payload) -> reason or None ---------------------------------------------

def nohup_after_and(cmd: str, data: dict) -> str | None:
    """`… && nohup … &` backgrounds the WHOLE && chain (cd and assignments included); a PID file written
    after it then holds the subshell's pid, not the program's."""
    if _s(r"&&[^;\n]*nohup", cmd):
        return ("'&& ... nohup' backgrounds the whole && chain (cd and assignments included; a PID file gets the "
                "subshell). Put the launch in its own script file, or separate steps with ';' "
                "(cd X; nohup ./run.sh > log 2>&1 < /dev/null & echo $! > pid).")
    return None


def pkill_full(cmd: str, data: dict) -> str | None:
    """`pkill -f <pattern>`: the pattern is also in the tool's own `bash -c` command line, so it kills the
    calling shell (exit 144) and the rest of the command never runs. Matched inside quotes too: the
    remote `bash -c` of `ssh host 'pkill -f …'` holds the pattern as well."""
    if _s(r"(?:^|[;&|(`\s\"'])pkill(?:\s+[^;&|\s]+)*\s+(?:-[A-Za-z]*f[A-Za-z]*|--full)(?:\s|$)", cmd):
        return ("'pkill -f <pattern>' matches its own bash -c command line and kills the calling shell. Find the "
                "PID first (pgrep -af '<pattern>' or ps -eo pid,pgid,args), then kill <PID> or kill -- -<PGID>.")
    return None


def kill_by_grep(cmd: str, data: dict) -> str | None:
    """`kill $(pgrep …)`, `ps … | grep … | xargs kill`: same trap as pkill -f, the pattern is in this
    tool's own command line. Flags between xargs and kill (`xargs -r kill`) count too."""
    if not _s(B + r"kill(?:\s+-[A-Za-z0-9]+)*(?:[\s;&|)]|$)", cmd):
        return None
    xk = r"\|\s*xargs(?:\s+-[A-Za-z0-9]+)*\s+kill"
    if _s(r"\$\(\s*(?:ps\s[^)]*\|\s*grep|pgrep)[^)]*\)|ps\s[^;&|]*\|\s*grep[^;&|]*" + xk + r"|pgrep[^;&|]*" + xk, cmd):
        return ("killing PIDs selected by 'ps | grep <pattern>' or 'pgrep <pattern>' kills this tool's own shell (the "
                "pattern sits in its command line; exit 144). Kill by a recorded PID (echo $! > x.pid at launch) "
                "and its children via ps -eo pid,ppid.")
    return None


def _target_dir(cmd: str, cwd: str) -> str:
    m = re.search(r"git\s+-C\s+([^\s;&|]+)", cmd)
    d = m.group(1) if m else None
    if not d:
        cds = re.findall(r"(?:^|[;&(|\s])cd\s+([^;&|\s]+)", cmd, re.M)
        d = cds[-1] if cds else None
    d = d or cwd
    return os.path.expanduser(d) if d else ""


def reset_with_staged(cmd: str, data: dict) -> str | None:
    """`git reset` (other than --soft) or `git stash` (push/save/bare) in a repo whose index holds staged
    changes: in a checkout shared by several sessions those are usually another session's, and a partly
    staged file cannot be restored. Override when the staged work is yours: ALLOW_RESET_STAGED=1."""
    if not _s(B + r"git(?:\s+-[Cc]\s+\S+)*\s+(?:reset(?:\s|$)|stash(?:\s+(?:push|save|-)|\s*(?:$|[;&|])))", cmd):
        return None
    if _s(r"git[^;&|]*\sreset[^;&|]*--soft", cmd) or "ALLOW_RESET_STAGED=1" in cmd:
        return None
    d = _target_dir(cmd, data.get("cwd") or "")
    if not d:
        return None
    try:
        if git(d, "rev-parse", "--git-dir", timeout=5).returncode != 0:
            return None
        if git(d, "diff", "--cached", "--quiet", timeout=5).returncode == 0:
            return None
        n = len([x for x in git(d, "diff", "--cached", "--name-only", timeout=5).stdout.splitlines() if x])
    except (OSError, subprocess.SubprocessError):
        return None
    return (f"{d} has {n} staged path(s) (git diff --cached --name-only), in a shared checkout usually another "
            "session's: git reset (other than --soft) / git stash would unstage or move them. Sync with "
            "git reset --soft <upstream> + git checkout <upstream> -- <its changed files> and compare "
            "git diff --cached before/after, or put ALLOW_RESET_STAGED=1 in the command if the staged work is yours.")


def push_into_pipe(cmd: str, data: dict) -> str | None:
    """`git push … | tail`: the pipe's exit code is the filter's, so a push refused by its pre-push hook
    reads as exit 0. A `timeout N` prefix is matched too."""
    gp = re.sub(r"&>>?", ">", re.sub(r"[0-9]*>&[0-9-]+", "", cmd))   # drop 2>&1 / &> so their '&' ends nothing
    if _s(r"(?:^|[;&(])\s*(?:timeout\s+(?:-[a-zA-Z]+\s+)*[0-9.]+[smhd]?\s+)?git(?:\s+-C\s+\S+)?\s+push"
          r"(?:\s[^;&|]*)?\|[^|]", gp):
        return ("'git push ... | <filter>' reports the FILTER's exit code, so a push refused by its pre-push hook "
                "reads as success. Redirect and record git's own code: "
                'git push > log 2>&1; echo "git push exit $?" >> log')
    return None


def verify_claims_unfixed(cmd: str, data: dict) -> str | None:
    """A `git commit` whose `Verify-Claims:` trailer ends on a tuple with mismatches (N/M/U/X, M > 0):
    the method says re-run until M = 0 (docs/VERIFY-CLAIMS.md). The LAST tuple on the last such line
    counts, so `27/3/3/13 (fixed, re-verified 4/0/0/0)` passes; `skipped (…)` passes. The message is read
    from the command text, or from `-F/--file <path>`. A message typed in an editor is not seen."""
    if not _s(r"git(?:\s+-C\s+\S+)?\s+commit", cmd):
        return None
    msg = cmd
    m = re.search(r"(?:-F|--file)[\s=]+([^\s;&|]+)", cmd)
    if m:
        mf = m.group(1).strip("\"'")
        cwd = data.get("cwd") or ""
        if not mf.startswith("/") and cwd:
            mf = os.path.join(cwd, mf)
        try:
            msg += "\n" + Path(mf).read_text(errors="replace")
        except OSError:
            pass
    lines = [ln for ln in msg.split("\n") if "Verify-Claims:" in ln and not re.search(r"Verify-Claims:\s*skipped", ln)]
    if not lines:
        return None
    tuples = re.findall(r"\b\d+/\d+/\d+/\d+\b", lines[-1])
    if not tuples:
        return None
    last = tuples[-1]
    mism = last.split("/")[1]
    if mism == "0":
        return None
    return (f"the Verify-Claims trailer ends on {last}: {mism} mismatch(es) not re-verified. Fix them, re-run the "
            "verifier until M = 0, and record it: 'N/M/U/X (fixed, re-verified n/0/u/x)'.")


def commit_options_after_dashdash(cmd: str, data: dict) -> str | None:
    """`git commit -- <paths> -F msg`: git reads -F/-m after `--` as pathspecs ("pathspec '-F' did not
    match"), so the commit fails. Only the first line of each commit segment is read (heredoc bodies are
    ignored)."""
    for ln in cmd.split("\n"):
        if not re.search(r"git.*commit", ln):
            continue
        m = re.search(r"git(?:\s+-[A-Za-z]+\s+\S+)*\s+commit[^;&|]*", ln)
        if m and re.search(r"\s--\s.*\s(?:-F|-m|--file|--message)(?:[\s=]|$)", m.group(0)):
            return ("in this git commit, -F/-m comes after '--', so git reads it as a pathspec and the commit fails. "
                    "Put options first, paths last: git commit -F - -- <paths>.")
    return None


BLOCK_RULES: list[Callable[[str, dict], str | None]] = [
    nohup_after_and, pkill_full, kill_by_grep, reset_with_staged, push_into_pipe,
    verify_claims_unfixed, commit_options_after_dashdash,
]


# --- WARN rules ------------------------------------------------------------------------------------

def _self_names() -> set[str]:
    names = set()
    try:
        names.add(socket.gethostname().split(".")[0])
    except OSError:
        pass
    try:
        out = subprocess.run(["hostname", "-I"], capture_output=True, text=True, timeout=2).stdout
        names.update(out.split())
    except (OSError, subprocess.SubprocessError):
        pass
    return {n for n in names if n}


def ssh_to_self(cmd: str, data: dict, self_names: set[str] | None = None) -> str | None:
    """`ssh <this host> …`: a session that does not know which host it runs on reads a host-key or connect
    error as "that host is unreachable", while it is already on it. The words of each ssh segment (up to
    the first quote or ;|&), user@ stripped, are compared with this host's short name and its addresses
    (`hostname -I`)."""
    if not _s(B + r"ssh\s", cmd):
        return None
    names = _self_names() if self_names is None else self_names
    for m in re.finditer(B + r"ssh\s([^\"';&|]*)", cmd, re.M):
        for w in m.group(1).split():
            t = w.rsplit("@", 1)[-1]
            if t in names:
                return (f"'ssh {w}' targets THIS host: you are already on it, so run the command locally. A host-key "
                        f"or connect error here says nothing about whether {t} is reachable.")
    return None


def range_log_head(cmd: str, data: dict) -> str | None:
    """`git log A..B | head`: a truncated range listing was reported as "3 unpushed commits"; it was 18."""
    if _s(r"git(?:\s+-C\s+\S+)?\s+log[^|;&]*[^.]\.\.[^.][^|;&]*\|\s*head", cmd):
        return ("'git log A..B | head' shows at most N lines, so it is not a count of A..B. For 'how many "
                "ahead/unpushed', run 'git rev-list --count A..B' and report that number.")
    return None


def listing_head(cmd: str, data: dict) -> str | None:
    """`git status | head`, `ls | head`, `find | head`: a truncated listing showed 2 untracked files where
    there were 4, and "two" went into three replies. Passes when the command also counts (wc -l,
    rev-list --count)."""
    if (_s(r"(?:git[^|;&]*\s(?:status|ls-files|branch)|(?:^|[;&|(`\s])(?:ls|find))(?:\s[^|;&]*)?\|\s*head(?:\s|$)", cmd)
            and not _s(r"wc\s+-l|rev-list\s+--count", cmd)):
        return ("a '| head' listing shows at most N lines. If you will report a count or 'only these', state the "
                "denominator (N of M): add '| wc -l' or run the count separately (git rev-list --count, "
                "git status --short | wc -l).")
    return None


def git_names_filtered(cmd: str, data: dict) -> str | None:
    """`git ls-files | grep …` without -z or core.quotePath=false: git quotes non-ASCII names
    ("gr\\303\\270nli.jpg"), so a name filter silently skips them. A count of files came out 46 short
    of the true total this way."""
    if (_s(r"git(?:\s+-[A-Za-z]+\s+\S+)*\s+(?:ls-files|ls-tree|diff\s+[^|;&]*--name-only|status)[^|;&]*\|\s*"
           r"(?:grep|awk|sed|comm)", cmd)
            and not _s(r"\s-z(?:\s|$)|quote[Pp]ath=false|--null", cmd)):
        return ("git quotes non-ASCII file names in this listing (\"gr\\303\\270nli.jpg\"), so grep/awk/sed/comm on "
                "names skip those files and the count comes out short. Use 'git -c core.quotePath=false ...' or "
                "'-z' (and read NUL-separated) before filtering by name.")
    return None


def sed_py_without_B(cmd: str, data: dict) -> str | None:
    """`sed -i` on a .py file plus a Python run in the same call: a same-size edit restored within the same
    second leaves the edited version's .pyc trusted, and later runs silently execute the edited code."""
    if (_s(r"sed\s+(?:-[a-zA-Z]*i\S*|--in-place\S*)(?:\s|$)", cmd)
            and _s(r"[A-Za-z0-9_/.-]+\.py(?:[\s;&|\"]|$)", cmd)
            and _s(r"(?:python[0-9.]*|pytest)(?:\s|$)", cmd)
            and not _s(r"PYTHONDONTWRITEBYTECODE=1|python[0-9.]*\s+(?:-[a-zA-Z]*\s+)*-B(?:\s|$)", cmd)):
        return ("this edits a .py file with sed -i and runs Python in the same call without bytecode caching off. "
                "A same-size edit restored within the same second leaves the edited version's .pyc trusted. Use "
                "PYTHONDONTWRITEBYTECODE=1 / python -B, or delete __pycache__ after restoring.")
    return None


def _zone() -> str:
    """This host's zone, e.g. "UTC, UTC+0000"."""
    from datetime import datetime
    return datetime.now().astimezone().strftime("%Z, UTC%z")


def local_file_times(cmd: str, data: dict) -> str | None:
    """find -printf %T / -newermt, ls --time-style, date -r, stat %y print or compare LOCAL times; one was
    read as UTC and a correct estimate was called wrong. Passes with TZ=UTC."""
    if (_s(r"-printf\s+\S*%[TtAC]|-newermt|--time-style|date\s+(?:-[a-zA-Z]+\s+)*-r\s|"
           r"stat\s+(?:-[a-zA-Z]+\s+)*(?:-c|--format(?:=|\s))[^;&|]*%[yxz]", cmd)
            and not _s(B + UTC_TZ + r"(?:\s|$)", cmd)):
        return (f"this host's zone is {_zone()}: find -printf %T / -newermt / ls --time-style / date -r / stat %y use "
                "LOCAL time, not UTC. Prefix the command with TZ=UTC, or label the times as local before comparing "
                "them with UTC times.")
    return None


def uptime_local(cmd: str, data: dict) -> str | None:
    """`uptime` prints the local wall-clock time with no zone marker; it went into a draft as UTC.
    Passes: `uptime -p` (a duration only) or TZ=UTC before it."""
    if (_s(B + r"uptime(?:\s|$|[;&|)])", cmd)
            and not _s(B + r"uptime\s+(?:-p|--pretty)(?:\s|$|[;&|)])", cmd)
            and not _s(B + UTC_TZ + r"\s+uptime", cmd)):
        return (f"'uptime' prints this host's LOCAL time ({_zone()}) with no zone marker. Run 'date -u' for a UTC "
                "time, or label uptime's clock as local before writing it down.")
    return None


def journalctl_local_since(cmd: str, data: dict) -> str | None:
    """journalctl --since/--until read their times in the LOCAL zone, even with --utc (which changes only
    the output); a window an hour off was read as the intended one. Passes: TZ=UTC or a zone in the time."""
    if (_s(B + r"journalctl\s", cmd)
            and _s(r"--(?:since|until)[= ]+\"?[0-9]{4}-[0-9]{2}-[0-9]{2}[ T][0-9]{1,2}:[0-9]{2}", cmd)
            and not _s(r"--(?:since|until)[= ]+\"?[0-9-]+[ T][0-9:]+\s*(?:UTC|Z|[+-][0-9]{2}:?[0-9]{2})", cmd)
            and not _s(B + UTC_TZ + r"\s+journalctl", cmd)):
        return (f"journalctl --since/--until take LOCAL time ({_zone()}) even with --utc. Prefix TZ=UTC, or write the "
                "zone in the time (\"YYYY-MM-DD HH:MM UTC\").")
    return None


def git_date_zone(cmd: str, data: dict) -> str | None:
    """git --date=format: prints each commit's OWN zone; --date=local / format-local: / iso-local print this
    host's zone. A commit's hour was read one off this way."""
    if _s(r"--date=format:", cmd):
        return ("git --date=format: prints each commit's own time zone, not UTC. Use TZ=UTC git ... "
                "--date=format-local:'%H:%M' for UTC, or %z in the format.")
    if (_s(r"--date=(?:local|format-local:|iso-local|iso8601-local|rfc-local|default-local)", cmd)
            and not _s(B + UTC_TZ + r"(?:\s|$)", cmd)):
        return f"git --date=*local prints this host's local time ({_zone()}). Prefix TZ=UTC for UTC."
    return None


def crontab_list(cmd: str, data: dict) -> str | None:
    """A crontab listing shows hours in the host's zone; `5-20` was written into a plan as UTC hours."""
    if _s(B + r"crontab\s+(?:-u\s+\S+\s+)?-l", cmd):
        return (f"crontab hours are in this host's zone ({_zone()}) unless the file sets CRON_TZ. Convert before "
                "writing them as UTC.")
    return None


CRON_LINE = re.compile(r"^\s*(?:@[a-z]+|[-0-9*/,]+\s+[-0-9*/,]+\s+[-0-9*/,A-Za-z]+\s+[-0-9*/,A-Za-z]+\s+"
                       r"[-0-9*/,A-Za-z]+)\s")


def crontab_bare_percent(cmd: str, data: dict) -> str | None:
    """Installing a crontab line with a bare `%`: cron turns an unescaped % into a newline and cuts the
    command there (crontab(5)), so the job silently runs a truncated command. Reads `crontab <file>` and
    schedule lines written inline (echo/heredoc piped into `crontab -`)."""
    if not _s(B + r"crontab(?:\s|$)", cmd):
        return None
    if _s(B + r"crontab\s+(?:-[a-zA-Z]*[lre][a-zA-Z]*)(?:\s|$)[^|]*$", cmd):
        return None
    cands = re.findall(B + r"crontab(?:\s+-u\s+\S+)?\s+([^-;&|\s][^;&|\s]*)", cmd, re.M)
    cf = cands[-1] if cands else ""
    if "$" in cf or "`" in cf:
        cf = ""                                  # a path built from shell variables cannot be resolved here
    text = []
    if cf:
        p = os.path.expanduser(cf)
        if not os.path.isabs(p):
            p = os.path.join(data.get("cwd") or ".", p)
        try:
            text += Path(p).read_text(errors="replace").splitlines()
        except OSError:
            pass
    for ln in cmd.replace(";", "\n").split("\n"):
        text.append(re.sub(r"^\s*(?:echo|printf)\s+['\"]?", "", ln))
    for ln in text:
        if CRON_LINE.search(ln) and not re.match(r"^\s*#", ln) and re.search(r"(?:^|[^\\])%", ln):
            return ("this installs a crontab line with a bare '%': cron turns an unescaped % into a newline and cuts "
                    "the command there (crontab(5)), so the job silently runs a truncated command. Escape every % as "
                    "\\% in the crontab line (plain % stays right in a shell or script). Line: " + ln[:160])
    return None


def du_find_over_ssh(cmd: str, data: dict) -> str | None:
    """du/find over ssh without sudo: directories the remote user cannot read are skipped, so a folder of
    over a thousand files was called "empty". With 2>/dev/null not even the Permission denied lines are
    left to show it."""
    if (_s(r"(?:^|[^A-Za-z0-9_.-])ssh\s", cmd)
            and _s(r"(?:^|[;&|'\"(`\s])(?:du|find)\s", cmd)
            and not _s(r"sudo(?:\s+-[a-zA-Z]+)*\s+(?:du|find)\s", cmd)):
        return ("du/find over ssh without sudo: directories the remote user cannot read are skipped silently (more "
                "so with 2>/dev/null), so an EMPTY or small result proves nothing. Before calling a dir empty or "
                "sizing it, count the 'Permission denied' lines (keep stderr) or run it with the host's sudo grant; "
                "say 'could not read' otherwise.")
    return None


WARN_RULES: list[Callable[[str, dict], str | None]] = [
    ssh_to_self, range_log_head, listing_head, git_names_filtered, sed_py_without_B, local_file_times,
    uptime_local, journalctl_local_since, git_date_zone, crontab_list, crontab_bare_percent, du_find_over_ssh,
]


def check(data: dict) -> Verdict:
    if data.get("tool_name") not in (None, "Bash"):
        return allow()
    cmd = (data.get("tool_input") or {}).get("command") or ""
    if not isinstance(cmd, str) or not cmd:
        return allow()
    for rule in BLOCK_RULES:
        reason = rule(cmd, data)
        if reason:
            return block(NOT_RUN + reason)
    notes = [f"{NAME}: {r}" for r in (rule(cmd, data) for rule in WARN_RULES) if r]
    return warn(" ".join(notes)) if notes else allow()


def main(stdin=None, stdout=None, stderr=None) -> int:
    from ._hook import run
    return run(NAME, check, stdin, stdout, stderr)
