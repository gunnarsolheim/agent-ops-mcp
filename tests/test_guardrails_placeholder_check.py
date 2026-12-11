"""placeholder-check: placeholders in command blocks for the user block the reply; program code,
heredocs, redirects and prose outside blocks do not."""
import pytest

from agent_ops.guardrails import placeholder_check
from agent_ops.guardrails._hook import BLOCK, PASS

F = "```"


def stop(text, **extra):
    return {"hook_event_name": "Stop", "last_assistant_message": text, **extra}


@pytest.mark.parametrize("text,found", [
    (f"Run:\n{F}bash\nssh <host> uptime\n{F}\n", "<host>"),
    (f"{F}\ncurl -H 'Authorization: <the token>' https://api.example/\n{F}\n", "<the token>"),
    (f"{F}sh\nexport APP_ID=<APP_ID>\n{F}\n", "<APP_ID>"),
    (f"{F}console\nmysql -u root --password=CHANGEME\n{F}\n", "CHANGEME"),
    (f"{F}\nscp f YOUR_USER@box:/tmp/\n{F}\n", "YOUR_USER"),
    (f"Use your application id in place of APPID:\n{F}bash\nmv key.pem APPID.pem\n{F}\n",
     "APPID (the prose says to replace it)"),
])
def test_placeholders_in_command_blocks_block(text, found):
    v = placeholder_check.check(stop(text))
    assert v.action == BLOCK and found in v.message


@pytest.mark.parametrize("text", [
    f"{F}java\nMap<String, Integer> m = new HashMap<>();\n{F}\n",            # program code
    f"{F}python\nx: list[int] = []  # replace NAME later\n{F}\n",
    f"{F}bash\ncat <<EOF > out.txt\nhello\nEOF\nsort < in.txt\n{F}\n",       # heredoc + redirect
    f"{F}bash\ngcc -include <stdio.h> x.c\n{F}\n",
    "Replace <host> with the box name, then run the command I send next.",  # prose, no block
    f"{F}bash\nmysql -u app -p\n{F}\nType the password you generated. [placeholder-ok]",
    f"{F}bash\nssh build.example uptime\n{F}\n",
])
def test_finished_commands_and_program_code_pass(text):
    assert placeholder_check.check(stop(text)).action == PASS, text


def test_stop_hook_active_passes():
    assert placeholder_check.check(stop(f"{F}\nssh <host>\n{F}\n", stop_hook_active=True)).action == PASS


def test_cli(run_hook):
    rc, out, err = run_hook("placeholder-check", stop(f"{F}\nssh <host> uptime\n{F}\n"))
    assert rc == 2 and "<host>" in err
    assert run_hook("placeholder-check", stop("All done.")) == (0, "", "")
