"""bash-guard: each general rule blocks or warns on the habit it was written for, and lets the safe form
and prose that only quotes the command pass. Test commands live in this file, never typed into a live
shell: a live guard would refuse them."""
import json

import pytest

from agent_ops.guardrails import bash_guard
from agent_ops.guardrails._hook import BLOCK, PASS, WARN


def payload(cmd, cwd=None, tool="Bash"):
    d = {"hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": {"command": cmd}}
    if cwd:
        d["cwd"] = str(cwd)
    return d


def verdict(cmd, cwd=None):
    return bash_guard.check(payload(cmd, cwd))


BLOCKED = [
    ("git push 2>&1 | tail -5", "FILTER's exit code"),
    ("timeout 60 git push origin main 2>&1 | tail -1", "FILTER's exit code"),
    ("cd repo && git -C /x push | grep -v remote", "FILTER's exit code"),
    ("cd /srv/app && nohup ./run.sh > log 2>&1 &", "backgrounds the whole && chain"),
    ("pkill -f 'python worker.py'", "kills the calling shell"),
    ("ssh host 'pkill -f worker'", "kills the calling shell"),
    ("pkill --full worker", "kills the calling shell"),
    ("kill $(pgrep -f worker)", "own shell"),
    ("ps aux | grep worker | xargs -r kill", "own shell"),
    ("pgrep -f worker | xargs kill -9", "own shell"),
    ("git commit -q -- a.txt -m 'msg'", "comes after '--'"),
    ('git commit -m "x\n\nVerify-Claims: 12/2/0/0"', "2 mismatch(es)"),
    ('git commit -m "x\n\nVerify-Claims: 27/3/3/13 (fixed, re-verified 4/1/0/0)"', "1 mismatch(es)"),
]


@pytest.mark.parametrize("cmd,needle", BLOCKED)
def test_blocks(cmd, needle):
    v = verdict(cmd)
    assert v.action == BLOCK, cmd
    assert "WHOLE COMMAND NOT RUN" in v.message
    if needle:
        assert needle in v.message


PASSING = [
    "git push > /tmp/push.log 2>&1; echo \"git push exit $?\" >> /tmp/push.log",
    "git push || echo failed",                                       # || is not a pipe into a filter
    'echo "never run git push | tail, it hides the exit code"',      # prose quoting the command
    "git log --oneline | head -3",                                   # a log, not a push
    "cd /srv/app; nohup ./run.sh > log 2>&1 < /dev/null & echo $! > pid",
    "pgrep -af worker",                                              # look first: no kill
    "kill 12345",
    "kill -- -4242",
    "git commit -F - -- a.txt",
    'git commit -m "x\n\nVerify-Claims: 27/3/3/13 (fixed, re-verified 4/0/0/0)"',
    'git commit -m "x\n\nVerify-Claims: skipped (no factual claims)"',
    "git status",
]


@pytest.mark.parametrize("cmd", PASSING)
def test_passes(cmd):
    assert verdict(cmd).action == PASS, (cmd, verdict(cmd).message)


def test_verify_claims_tuple_is_read_from_the_message_file(tmp_path):
    (tmp_path / "msg.txt").write_text("subject\n\nVerify-Claims: 8/1/0/0\n")
    assert verdict("git commit -F msg.txt", cwd=tmp_path).action == BLOCK
    (tmp_path / "msg.txt").write_text("subject\n\nVerify-Claims: 8/0/0/0\n")
    assert verdict("git commit -F msg.txt", cwd=tmp_path).action == PASS


def test_heredoc_body_after_dashdash_is_not_read_as_options():
    cmd = "git commit -F - -- a.txt <<'EOF'\nsubject\n\n-m is mentioned here -- and -F too\nEOF"
    assert verdict(cmd).action == PASS


# --- reset/stash over staged work (needs a repo) ---------------------------------------------------

def test_reset_and_stash_refused_when_the_index_holds_staged_work(repo):
    (repo.path / "peer.txt").write_text("a peer's staged work\n")
    repo.git("add", "--", "peer.txt")
    for cmd in ("git reset -q --keep origin/main", "git stash", "git stash push -m x", "git reset HEAD"):
        v = verdict(cmd, cwd=repo.path)
        assert v.action == BLOCK, cmd
        assert "1 staged path(s)" in v.message
    v = verdict(f"cd {repo.path} && git reset --hard", cwd="/")
    assert v.action == BLOCK                                         # the cd target is the repo checked


@pytest.mark.parametrize("cmd", [
    "git reset --soft origin/main",
    "ALLOW_RESET_STAGED=1 git reset -q",
    "git stash list",
    "git stash show -p",
])
def test_reset_safe_forms_pass_even_with_staged_work(repo, cmd):
    (repo.path / "peer.txt").write_text("x\n")
    repo.git("add", "--", "peer.txt")
    assert verdict(cmd, cwd=repo.path).action == PASS


def test_reset_with_a_clean_index_passes(repo):
    assert verdict("git reset --hard", cwd=repo.path).action == PASS
    assert verdict("git stash", cwd=repo.path).action == PASS


# --- WARN rules -------------------------------------------------------------------------------------

WARNED = [
    ("git log origin/main..HEAD | head -3", "rev-list --count"),
    ("git status -sb | head -5", "denominator"),
    ("ls /data | head", "denominator"),
    ("git ls-files | grep '\\.jpg$'", "quotePath"),
    ("git diff --name-only HEAD~3 | awk '{print}'", "quotePath"),
    ("sed -i 's/a/b/' mod.py && python -m pytest -q", ".pyc"),
    ("find . -newermt '1999-01-02 13:00' -printf '%TH:%TM %p\\n'", "LOCAL time"),
    ("stat -c '%y' file.txt", "LOCAL time"),
    ("uptime", "LOCAL time"),
    ('journalctl -u app --utc --since "1999-01-02 10:10"', "LOCAL time"),
    ("git log --date=format:'%H:%M' -3", "own time zone"),
    ("git log --date=local -1", "local time"),
    ("crontab -l", "CRON_TZ"),
    ("echo '*/5 * * * * curl -s http://x/?t=$(date +%s)' | crontab -", "bare '%'"),
    ("ssh box 'du -sh /srv/data'", "Permission denied"),
    ("ssh box find /srv -name '*.log' 2>/dev/null", "2>/dev/null"),
]


@pytest.mark.parametrize("cmd,needle", WARNED)
def test_warns(cmd, needle):
    v = verdict(cmd)
    assert v.action == WARN, cmd
    assert needle in v.message


PASS_WARNLESS = [
    "git rev-list --count origin/main..HEAD",
    "git status --short | head -5; git status --short | wc -l",      # the count is in the command
    "git -c core.quotePath=false ls-files | grep jpg",
    "git ls-files -z | grep -z jpg",
    "PYTHONDONTWRITEBYTECODE=1 sed -i 's/a/b/' mod.py && python -m pytest -q",
    "sed -i 's/a/b/' mod.py && python -B -m pytest -q",
    "TZ=UTC find . -newermt '1999-01-02 13:00'",
    "uptime -p",
    "TZ=UTC uptime",
    'journalctl --since "1999-01-02 10:10 UTC"',
    'TZ=UTC journalctl --since "1999-01-02 10:10"',
    "journalctl --since today",
    "TZ=UTC git log --date=format-local:'%H:%M' -1",
    "echo '*/5 * * * * /usr/local/bin/job --stamp \\%s' | crontab -",
    "ssh box 'sudo du -sh /srv/data'",
    "du -sh /srv/data",                                              # local, no ssh
    "echo done",
]


@pytest.mark.parametrize("cmd", PASS_WARNLESS)
def test_safe_forms_do_not_warn(cmd):
    v = verdict(cmd)
    assert v.action == PASS, (cmd, v.message)


def test_crontab_file_with_bare_percent_warns(tmp_path):
    (tmp_path / "jobs.cron").write_text("# m h dom mon dow\n0 3 * * * /usr/bin/backup --tag $(date +%F)\n")
    assert verdict("crontab jobs.cron", cwd=tmp_path).action == WARN
    (tmp_path / "jobs.cron").write_text("0 3 * * * /usr/bin/backup --tag $(date +\\%F)\n")
    assert verdict("crontab jobs.cron", cwd=tmp_path).action == PASS


def test_ssh_to_this_host_warns_and_another_host_does_not():
    names = {"buildbox", "192.0.2.10"}
    assert "THIS host" in bash_guard.ssh_to_self("ssh me@buildbox 'ls'", {}, names)
    assert bash_guard.ssh_to_self("ssh -p 22 192.0.2.10 uptime", {}, names)
    assert bash_guard.ssh_to_self("ssh other.example 'ls'", {}, names) is None


def test_warnings_are_joined():
    v = verdict("uptime; crontab -l")
    assert v.action == WARN and v.message.count("bash-guard:") == 2


def test_other_tools_and_empty_commands_pass():
    assert bash_guard.check(payload("git push | tail", tool="Edit")).action == PASS
    assert bash_guard.check({"tool_name": "Bash", "tool_input": {}}).action == PASS


# --- through the CLI --------------------------------------------------------------------------------

def test_cli_block_is_exit_2_with_stderr(run_hook):
    rc, out, err = run_hook("bash-guard", payload("git push 2>&1 | tail -1"))
    assert rc == 2 and out == "" and "WHOLE COMMAND NOT RUN" in err


def test_cli_warn_is_exit_0_with_additional_context(run_hook):
    rc, out, err = run_hook("bash-guard", payload("git log a..b | head"))
    assert rc == 0 and err == ""
    hso = json.loads(out)["hookSpecificOutput"]
    assert hso["hookEventName"] == "PreToolUse" and "rev-list --count" in hso["additionalContext"]


def test_cli_pass_is_silent(run_hook):
    assert run_hook("bash-guard", payload("echo 'git push | tail'")) == (0, "", "")
