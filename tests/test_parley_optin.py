"""`kas parley on|off`: off by default, reversible, and careful with the user's own
settings. Uses a fake `parley` on PATH, so nothing leaves the machine.

Run:  uv run python tests/test_parley_optin.py
"""

import json
import os
import pathlib
import sys
import tempfile
import types

sys.path.insert(0, ".")

home, work, bin_ = (pathlib.Path(tempfile.mkdtemp()) for _ in range(3))
os.environ["KAS_HOME"] = str(home)
os.environ["CLAUDE_CODE_ENTRYPOINT"] = "cli"  # kas started from inside another agent
os.environ["PARLEY_SESSION"] = "someone-else"

from agent.adapters import parley
from agent.adapters.tools.executor import ToolRunner
from agent.core.hooks import admit_prompt, run_tool

settings, skill = home / "settings.json", home / "skills/parley/SKILL.md"
notices: list[str] = []
io = types.SimpleNamespace(notice=notices.append)


def start(sid: str = "s-1") -> ToolRunner:
    r = ToolRunner(work, yolo=True, io=io)
    r.hooks.session_id = sid
    return r


def bash(r: ToolRunner, command: str) -> tuple[str, bool]:
    def execute(args, approved):
        return r.run("bash", args, approved)

    return run_tool(r.hooks, io, "bash", {"command": command}, execute, "toolu_1")


# not enabled: no hooks, no skill, no trace
r = start()
assert not parley.is_on() and not r.hooks.hooks and not r.hooks.env and not r.skills.skills
assert bash(r, "echo $PARLEY_SESSION")[0] == "someone-else"
path = os.environ["PATH"]
os.environ["PATH"] = str(bin_)
assert parley.main(["on"]) == 1 and not settings.exists(), "no parley installed: change nothing"
os.environ["PATH"] = f"{bin_}:{path}"
print("off by default: OK")

# on, next to settings the user already has; twice is the same as once; off restores
mine = {"model": "x", "env": {"A": "1"}, "hooks": {"Stop": [{"hooks": [{"command": "true"}]}]}}
settings.write_text(json.dumps(mine))
log = work / "log"
(bin_ / "parley").write_text(
    f"""#!/bin/sh
body="$(cat)"
who="$PARLEY_SESSION/$CLAUDE_CODE_SESSION_ID/$CLAUDE_CODE_ENTRYPOINT"
printf '%s|%s|%s\\n' "$*" "$who" "$body" >> {log}
case "$1$body" in gate*"gh pr merge"*) echo "needs approval" >&2; exit 2;; esac
"""
)
(bin_ / "parley").chmod(0o755)
assert parley.main(["on"]) == 0
once = settings.read_text()
assert parley.main(["on"]) == 0 and settings.read_text() == once and parley.is_on()
print("enable is idempotent: OK")

# a session: every event reaches parley under the kas session, with the agent guard on
r = start()
assert not r.hooks.problems and "parley" in r.skills.skills
admit_prompt(r.hooks, io, "hi")
assert bash(r, "echo $PARLEY_SESSION")[0] == "s-1"
out, err = bash(r, "gh pr merge 1")
assert err and "needs approval" in out, "the gate must hold with yolo on"
r.close()
r.close()
rows = [ln.split("|", 2) for ln in log.read_text().splitlines()]
assert {who for _, who, _ in rows} == {"s-1/s-1/kas"}, rows
events = [json.loads(b) for cmd, _, b in rows if cmd == "hook"]
names = [e["hook_event_name"] for e in events]
assert names[:4] == ["SessionStart", "UserPromptSubmit", "PreToolUse", "PostToolUse"], names
assert names.count("SessionEnd") == 1 and names[-1] == "SessionEnd"
assert events[2]["tool_use_id"] == events[3]["tool_use_id"] == "toolu_1"
assert all(e["session_id"] == "s-1" for e in events)
print("session wiring: OK")

# parley disappears after being enabled: the gate blocks instead of waving things through
(bin_ / "parley").unlink()
os.environ["PATH"] = "/usr/bin:/bin"
out, err = bash(start(), "echo hi")
assert err and "blocked by a hook" in out, (out, err)
print("gate fails closed: OK")

assert parley.main(["off"]) == 0
assert json.loads(settings.read_text()) == mine and not skill.exists() and not parley.is_on()
settings.write_text("{ broken")
assert parley.main(["on"]) == 1 and settings.read_text() == "{ broken"
print("disable restores the user's settings: OK")
print("all parley opt-in tests passed")
