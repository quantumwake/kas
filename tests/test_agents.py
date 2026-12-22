"""Named agents: where they're found, and what a turn sends for one.

Run:  uv run python tests/test_agents.py
"""

import os
import pathlib
import sys
import tempfile

sys.path.insert(0, ".")

home = pathlib.Path(tempfile.mkdtemp())
os.environ["KAS_HOME"] = str(home)

from agent.adapters import agents
from agent.adapters.tools.executor import ToolRunner
from agent.core.loop import select_tools, system_prompt
from agent.core.prompts import SYSTEM

work = pathlib.Path(tempfile.mkdtemp())


def write(path: pathlib.Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


assert agents.load(work) == {}

# yours, the project's, and the project's winning over yours
write(home / "agents/helper/AGENT.md", "---\ndescription: mine\n---\nHelp.")
write(home / "agents/reviewer/AGENT.md", "Not this one.")
write(
    work / ".kas/agents/reviewer/AGENT.md",
    "---\ndescription: finds bugs\nmodel: org/model\n---\nReview, never edit.\n",
)
write(
    work / ".kas/agents/reviewer/skills/how/SKILL.md",
    "---\nname: how\ndescription: how we review\n---\nLook hard.",
)
found = agents.load(work)
assert set(found) == {"helper", "reviewer"}
reviewer = found["reviewer"]
assert (reviewer.description, reviewer.purpose, reviewer.model) == (
    "finds bugs",
    "Review, never edit.",
    "org/model",
)
assert found["helper"].model is None
print("found in both places, the project's first: OK")

# its skills belong to it alone
runner, plain = ToolRunner(work, yolo=True, agent=reviewer), ToolRunner(work, yolo=True)
assert "how" in runner.skills.skills and "how" not in plain.skills.skills
assert any("how we review" in str(t) for t in select_tools(runner, False))
print("own skills reach the model, and only for that agent: OK")

# the purpose is added to the prompt; plain kas and subagents are unchanged
assert system_prompt(False, runner.purpose).endswith("# Your purpose\nReview, never edit.")
assert system_prompt(False, plain.purpose) == system_prompt(False)
assert system_prompt(True, runner.purpose) == SYSTEM
print("purpose in the system prompt: OK")

# `kas agents new`
path = agents.create("writer")
assert path == home / "agents/writer/AGENT.md" and agents.load(work)["writer"].model is None
assert agents.create("local", work) == work / ".kas/agents/local/AGENT.md"
for bad in ("writer", "../out", "a b", ""):
    try:
        agents.create(bad)
    except ValueError:
        continue
    raise AssertionError(f"{bad!r} should be refused")
print("create, and refuse bad or taken names: OK")

# the shipped example loads
example = pathlib.Path("examples/agents/reviewer/AGENT.md").resolve()
write(work / ".kas/agents/ex/AGENT.md", example.read_text(encoding="utf-8"))
assert agents.load(work)["ex"].purpose.startswith("You are a careful code reviewer")
print("example agent: OK")
