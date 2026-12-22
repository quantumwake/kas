"""Named agents: a purpose, and the skills that go with it.

    <root>/<name>/AGENT.md            frontmatter (description, model) + the purpose
    <root>/<name>/skills/<skill>/     skills only this agent has, as SKILL.md folders

`kas --agent <name>` adds the purpose to the system prompt and puts the agent's own
skills ahead of the usual ones. Roots, first match wins:

    <workdir>/.kas/agents, ~/.kas/agents

A project's agent is only text for the model: it can't run anything by itself, so
unlike hooks it needs no approval, and it is used only when you name it.
"""

import pathlib
from dataclasses import dataclass

from . import trust
from .skills import NAME, split_frontmatter

TEMPLATE = """\
---
description: {name}, in one line
# model: krasaee/Muse-Glimmer-1.5-30B-MLX-8bit   (started for you if no server is running)
---
You are {name}. Say here what this agent is for, what a good result looks like, and
what it must never do.

- Start by ...
- Finish with ...
"""


@dataclass(frozen=True)
class Agent:
    name: str
    description: str
    purpose: str
    model: str | None
    path: pathlib.Path  # the AGENT.md

    @property
    def skills_dir(self) -> pathlib.Path:
        return self.path.parent / "skills"


def roots(workdir) -> list[pathlib.Path]:
    return [pathlib.Path(workdir) / ".kas" / "agents", trust.user_dir() / "agents"]


def load(workdir) -> dict[str, Agent]:
    found: dict[str, Agent] = {}
    for root in roots(workdir):
        for path in sorted(root.glob("*/AGENT.md")):
            name = path.parent.name
            if name in found or not NAME.fullmatch(name):
                continue
            try:
                meta, body = split_frontmatter(path.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError):
                continue
            about = " ".join(str(meta.get("description") or "").split())
            model = str(meta.get("model") or "").strip() or None
            found[name] = Agent(name, about, body.strip(), model, path)
    return found


def create(name: str, workdir=None) -> pathlib.Path:
    """Write a starter agent: yours, or the project's when `workdir` is given."""
    if not NAME.fullmatch(name):
        raise ValueError(f"{name!r} can't be a name: use letters, digits, - and _")
    root = roots(workdir)[0] if workdir else trust.user_dir() / "agents"
    path = root / name / "AGENT.md"
    if path.exists():
        raise ValueError(f"{path} already exists")
    (path.parent / "skills").mkdir(parents=True, exist_ok=True)
    path.write_text(TEMPLATE.format(name=name), encoding="utf-8")
    return path


def main(argv: list[str]) -> int:
    """`kas agents [new NAME [--project]]`"""
    workdir = pathlib.Path.cwd()
    if not argv:
        agents = load(workdir)
        for a in agents.values():
            print(f"  {a.name.ljust(18)} {a.description}{f'  [{a.model}]' if a.model else ''}")
        print(
            "\nstart one:  kas --agent NAME"
            if agents
            else "no agents yet. Make one:  kas agents new NAME"
        )
        return 0
    project = "--project" in argv
    rest = [a for a in argv if a != "--project"]
    if len(rest) != 2 or rest[0] != "new":
        print(
            "usage: kas agents                        list them\n"
            "       kas agents new NAME [--project]   make one (--project: in this folder)"
        )
        return 2
    try:
        path = create(rest[1], workdir if project else None)
    except ValueError as exc:
        print(exc)
        return 1
    print(
        f"made {path}\n\n"
        f"1. write its purpose in that file\n"
        f"2. add skills (optional): {path.parent / 'skills'}/<skill>/SKILL.md\n"
        f"3. start it: kas --agent {rest[1]}"
    )
    return 0
