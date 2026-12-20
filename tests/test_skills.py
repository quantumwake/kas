"""Skills: discovery and precedence, frontmatter, rendering, and what the model is
offered. No model needed.

Run:  uv run python tests/test_skills.py
"""

import os
import pathlib
import sys
import tempfile
import types

sys.path.insert(0, ".")

home, work = pathlib.Path(tempfile.mkdtemp()), pathlib.Path(tempfile.mkdtemp())
os.environ["KAS_HOME"] = str(home)

from agent.adapters.skills import MAX_DESCRIPTION, SkillStore
from agent.adapters.tools.executor import ToolRunner
from agent.core.loop import select_tools


def add(root: pathlib.Path, folder: str, text: str) -> None:
    (root / folder).mkdir(parents=True, exist_ok=True)
    (root / folder / "SKILL.md").write_text(text)


io = types.SimpleNamespace(notice=print)


def names(r) -> list[str]:
    return [t["name"] for t in select_tools(r, is_subagent=False)]


assert "skill" not in names(ToolRunner(work, yolo=True, io=io))  # none: costs no tokens

add(work / ".kas/skills", "deploy", "---\nname: deploy\ndescription: Ship it\n---\nRun $ARGUMENTS.")
add(home / "skills", "deploy", "---\ndescription: the user's own\n---\nshadowed")
add(work / ".claude/skills", "lint", "---\ndescription: Use when: code is messy\n---\nRun ruff.")
add(home / "skills", "bare", "# Just a body\nno frontmatter")
add(home / "skills", "manual", "---\ndescription: d\ndisable-model-invocation: true\n---\nby hand")
add(home / "skills", "wordy", f"---\ndescription: {'x' * 900}\n---\nb")
add(home / "skills", "bad", "---\nname: ../evil\n---\nb")
(home / "skills/binary").mkdir()
(home / "skills/binary/SKILL.md").write_bytes(b"\xff\xfe\x00")

s = SkillStore(work)
assert s.skills["deploy"].description == "Ship it"  # the project wins over the user's
assert s.skills["lint"].description == "Use when: code is messy"  # not valid YAML, still read
assert s.skills["bare"].description == "Just a body"
assert len(s.skills["wordy"].description) == MAX_DESCRIPTION
assert len(s.problems) == 2 and "../evil" not in s.skills, s.problems
print("discovery: OK")

assert s.render("deploy", "staging").endswith("\n\nRun staging.")
assert s.render("lint", "a.py").endswith("Run ruff.\n\nArguments: a.py")
assert str(work.resolve()) in s.render("lint")  # so the model can find bundled files
assert s.render("nope") is None
print("render: OK")

r = ToolRunner(work, yolo=True, io=io)
tool = select_tools(r, is_subagent=False)[-1]
assert tool["name"] == "skill" and "- deploy: Ship it" in tool["description"]
assert "manual" not in tool["description"]
assert r.run("skill", {"name": "deploy", "args": "prod"})[0].endswith("Run prod.")
out, err = r.run("skill", {"name": "manual"})
assert err and "deploy" in out, "a user-only skill must not be loadable by the model"
# a skill added mid-session must not change the tool list (it would break the KV cache)
add(work / ".kas/skills", "late", "late")
assert select_tools(r, is_subagent=False)[-1] == tool
r.skills.reload()
assert "- late: late" in select_tools(r, is_subagent=False)[-1]["description"]
print("skill tool: OK")
print("all skill tests passed")
