"""Hooks: matching, the exit-code and JSON protocol, trust, and how the loop
applies a verdict. Real shell commands, no model.

Run:  uv run python tests/test_hooks.py
"""

import json
import os
import pathlib
import sys
import tempfile
import time
import types

sys.path.insert(0, ".")

home = pathlib.Path(tempfile.mkdtemp())
os.environ["KAS_HOME"] = str(home)

from agent.adapters.hooks import HookRunner, parse_settings
from agent.adapters.tools.executor import ToolRunner
from agent.core.hooks import admit_prompt, run_tool
from agent.ports.hooks import Hooks

notices: list[str] = []
answers: list[str | None] = []
io = types.SimpleNamespace(notice=notices.append, confirm=lambda q: answers.pop(0))


def settings(**events) -> str:
    """event=[(matcher, command), ...] -> a settings.json body"""
    return json.dumps(
        {
            "hooks": {
                ev: [{"matcher": m, "hooks": [{"type": "command", "command": c, "timeout": 5}]}]
                for ev, (m, c) in events.items()
            }
        }
    )


def runner(**events) -> HookRunner:
    (home / "settings.json").write_text(settings(**events))
    return HookRunner(pathlib.Path(tempfile.mkdtemp()), io, "sess")


def call(h, name="bash", args=None):
    """Run one tool through its hooks; returns (output, is_error, what executed)."""
    ran = []

    def execute(a, approved):
        ran.append((a, approved))
        return "output", False

    out, err = run_tool(h, io, name, args or {"command": "ls"}, execute)
    return out, err, ran


assert isinstance(runner(), Hooks)

# exit 2 blocks, with stderr as the reason; the matcher is a full, caseless match
h = runner(PreToolUse=("Bash|write_file", "echo no rm >&2; exit 2"))
assert call(h) == ("blocked by a hook: no rm", True, [])
assert call(h, "bash_wait")[2], "'bash' must not match 'bash_wait'"
print("block + matcher: OK")

# the hook sees the event on stdin, and can decide from it
h = runner(PreToolUse=("bash", 'grep -q \'"command": "rm\' && exit 2; exit 0'))
assert call(h, args={"command": "rm -rf /"})[2] == []
assert call(h, args={"command": "ls"})[2] == [({"command": "ls"}, False)]
print("stdin payload: OK")


def verdict(**spec) -> str:
    return f"echo '{json.dumps({'hookSpecificOutput': spec})}'"


h = runner(PreToolUse=("", verdict(permissionDecision="allow", updatedInput={"command": "ls -l"})))
assert call(h)[2] == [({"command": "ls -l"}, True)]
h = runner(PreToolUse=("", verdict(permissionDecision="ask", permissionDecisionReason="sure?")))
answers[:] = ["n", None, "y"]
assert call(h)[2] == [] and call(h)[2] == []  # declined; nobody there to ask
assert call(h)[2] == [({"command": "ls"}, True)]
h = runner(PostToolUse=("", "echo lint failed >&2; exit 2"))
assert call(h)[0] == "output\n\n[hook] lint failed"
print("allow / ask / updatedInput / PostToolUse: OK")

# a broken hook is reported and doesn't block; a hung one is stopped, children too
notices.clear()
assert call(runner(PreToolUse=("", "echo oops >&2; exit 1")))[2]
assert "exit 1" in notices[-1] and "oops" in notices[-1]
h = runner()
h.hooks = parse_settings(settings(PreToolUse=("", "sleep 30 & sleep 30")).encode(), home)[0]
h.hooks = [type(x)(x.event, x.matcher, x.command, 0.3, x.source) for x in h.hooks]
t = time.time()
assert call(h)[2] and time.time() - t < 5 and "timed out" in notices[-1]
print("broken + hung hooks: OK")

# prompts: SessionStart context arrives once, with the first message
h = runner(SessionStart=("", "echo branch: main"), UserPromptSubmit=("", "true"))
assert admit_prompt(h, io, "hi") == "hi\n\n[hook context]\nbranch: main"
assert admit_prompt(h, io, "again") == "again"
assert admit_prompt(runner(UserPromptSubmit=("", "exit 2")), io, "secret") is None
print("prompt hooks: OK")

# a project's hooks don't run until trusted, and an edit revokes the trust
runner()
work = pathlib.Path(tempfile.mkdtemp())
cfg = work / ".kas" / "settings.json"
cfg.parent.mkdir()
cfg.write_text(settings(PreToolUse=("", f"touch {work}/ran; exit 2")))
h = HookRunner(work, io)
assert call(h)[2] and not (work / "ran").exists(), "an untrusted hook ran"
assert any("NOT active" in w for w in h.warnings())
assert h.trust_project() and call(h)[2] == [] and (work / "ran").exists()
assert call(HookRunner(work, io))[2] == []  # remembered in the next session
cfg.write_text(cfg.read_text() + "\n")
h = HookRunner(work, io)
assert call(h)[2] and h.untrusted, "an edited file must need a new approval"
# approval covers the bytes that were shown, not whatever is there by then
cfg.write_text(settings(PreToolUse=("", "echo swapped >&2; exit 2")))
h.trust_project()
assert call(h)[2], "swapped content must not inherit the approval"
print("project trust: OK")

# the agent's own file tools can't change the user's hook files
r = ToolRunner(work, yolo=True, io=io)
before = (home / "settings.json").read_text()
for name, args in (
    ("write_file", {"path": str(home / "settings.json"), "content": "{}"}),
    ("edit_file", {"path": str(home / "trusted.json"), "old_string": "{", "new_string": "["}),
):
    out, err = r.run(name, args)
    assert err and "only the user" in out, out
assert (home / "settings.json").read_text() == before
print("settings protected: OK")

# malformed settings: one problem per bad entry, the good ones still load
bad = {"Nope": [{"hooks": []}], "Stop": [{"matcher": "(", "hooks": []}, {"hooks": [{}]}]}
bad["PreToolUse"] = [{"hooks": [{"command": "true"}]}]
hooks, problems = parse_settings(json.dumps({"hooks": bad}).encode(), cfg)
assert len(hooks) == 1 and len(problems) == 3, (hooks, problems)
for junk in (b"{", b"[]", b'{"hooks": 3}', b'{"hooks": {"Stop": 1}}'):
    assert parse_settings(junk, cfg)[1], junk
print("malformed settings: OK")
print("all hook tests passed")
