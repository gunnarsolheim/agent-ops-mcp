"""Test the claim-guard patterns in README.md. Run: python3 -I check_patterns.py (exit 1 on any failure).

Compiled with re.I, as the live guard does (src/agent_ops/resources.py, load_guards). The patterns in P are
the exact text to paste into resources.toml as single-quoted TOML literals.
"""
import re
import sys

# Start of a command, plus any run of prefixes: sudo [-opts], timeout N, nohup, exec, env, VAR=value.
# (Written out in each pattern below, so every pattern can be pasted on its own.)
P = {
 "uci over ssh (any option group, alias, sudo, quoted)":
   r'\bssh(?:\s+-\S+(?:\s+[^-\s]\S*)?)*\s+[\w.@-]+\s+(?:--\s+)?[\x27"]?(?:sudo\s+)?uci\s+(?:set|commit|delete|add|import)\b',
 "switch_set_* run directly or with -m":
   r'(?:^|[;&|(]\s*)(?:(?:sudo(?:\s+-\S+)*|timeout\s+\S+|nohup|exec|env|\w+=\S*)\s+)*(?:\./|[\w./-]*/)?switch_set_\w+\.py\b'
   r'|\bpython3?\s+-m\s+switch_set_\w+',
 "powershell -File via variable / encoded":
   r'(?:^|[;&|(]\s*)(?:(?:sudo(?:\s+-\S+)*|timeout\s+\S+|nohup|exec|env|\w+=\S*)\s+)*(?:[\w./\\:-]*[/\\])?(?:powershell|pwsh)(?:\.exe)?\b'
   r'[^|;&\n]*(?:-File\s+(?![^\s;&|]*[\\/][^\s;&|\\/$]*\.ps1\b)[^\s;&|]*\$|\s-(?:EncodedCommand|enc|ec|e)\b)',
 "tia.sh write verbs":
   r'(?:^|[;&|(]\s*)(?:(?:sudo(?:\s+-\S+)*|timeout\s+\S+|nohup|exec|env|\w+=\S*)\s+)*(?:(?:bash|sh)\s+)?(?:\./|[\w./-]*/)?tia\.sh\s+'
   r'(?:import|compile|download)\b',
}
YES = {
 "uci over ssh (any option group, alias, sudo, quoted)": [
   "ssh -oStrictHostKeyChecking=no root@10.0.0.1 uci set network.lan.ipaddr=1",
   "ssh router uci commit network",
   "ssh -q -i key root@r1 sudo uci set a.b=c",
   "ssh -o StrictHostKeyChecking=no router uci set a=b",
   "ssh router 'uci set a.b=c'", 'ssh router "uci commit network"', "ssh router -- uci set a=b",
   "ssh -p 2222 router 'sudo uci delete a.b'", "ssh router UCI SET a=b"],
 "switch_set_* run directly or with -m": [
   "./switch_set_x.py --port 3", "cd d && ./switch_set_vlan.py", "python3 -m switch_set_x", "/opt/bench/switch_set_x.py",
   "sudo ./switch_set_x.py", "sudo -E ./switch_set_x.py", "timeout 60 ./switch_set_x.py", "PORT=3 ./switch_set_x.py"],
 "powershell -File via variable / encoded": [
   "powershell -File $S", "cd d && powershell -File $S", 'pwsh -NoProfile -File "$SCRIPT" -x', "powershell -EncodedCommand AAAA",
   "powershell.exe -enc AAAA", "powershell -e AAAA", "powershell -EC AAAA", "powershell -file $S", "sudo pwsh -File $S",
   "powershell -ExecutionPolicy Bypass -File $S",
   # 2026-12-07: the script NAME is a variable, so no name pattern can judge it (WSL's 12-07 version let these pass)
   'powershell -File "$W"', "powershell -File ${W}", 'powershell -File "$W\\$S"', 'powershell -File "$W\\$S.ps1"',
   "powershell -File $S.ps1", 'powershell -File "$D.ps1\\$S"'],
 "tia.sh write verbs": ["tia.sh import project.zap", "cd /b && ./tia.sh import x", "bash ./tia.sh compile", "tia.sh download PLC1",
   "timeout 600 ./tia.sh compile", "sudo ./tia.sh download x", "TIA=1 ./tia.sh import x", "nohup bash tia.sh compile"],
}
NO = {
 "uci over ssh (any option group, alias, sudo, quoted)": [
   "ssh router uci show network", "ssh router uci get a.b", "echo 'ssh uci set is refused' > note.txt", "grep 'uci set' notes.md",
   "ssh router cat /etc/config/uci", "ssh router 'uci show'", 'ssh router "uci get a.b"'],
 "switch_set_* run directly or with -m": [
   "cat switch_set_x.py", "grep -n foo ./switch_set_x.py", "ls switch_set_*.py", "vim switch_set_x.py",
   "sudo cat switch_set_x.py", "echo sudo ./switch_set_x.py"],
 "powershell -File via variable / encoded": [
   "powershell -File check.ps1", "echo powershell -EncodedCommand is blocked", "grep -- -File notes", "powershell -Command Get-Date",
   "powershell -ExecutionPolicy Bypass -File check.ps1", "echo sudo pwsh -e AAAA",
   # 2026-12-07 (WSL: 5 of 7 refusals since 11-20 were this): only the folder is a variable, the script name is
   # literal, so the name patterns judge it like a literal path
   'powershell -File "$W\\tia-sessions.ps1"', 'pwsh -File "$W/tia-sessions.ps1" -x'],
 "tia.sh write verbs": ["tia.sh status", "cat tia.sh", "grep 'tia.sh import' README.md | wc -l && true",
   "sudo cat tia.sh", "timeout 60 ./tia.sh status", "echo sudo ./tia.sh import x"],
}
bad = 0
for k, rx in P.items():
    c = re.compile(rx, re.I)
    for s in YES[k]:
        if not c.search(s): bad += 1; print("MISS    ", k, "|", s)
    for s in NO[k]:
        if c.search(s): bad += 1; print("FALSEPOS", k, "|", s)
print("cases:", sum(len(v) for v in YES.values()), "should-match +", sum(len(v) for v in NO.values()), "should-pass; failures:", bad)
sys.exit(1 if bad else 0)
