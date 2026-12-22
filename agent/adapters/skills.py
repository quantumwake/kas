"""Skills: folders of instructions the model loads when a task calls for them.

    <root>/<name>/SKILL.md      frontmatter (name, description) + markdown body
    <root>/<name>/...           any scripts or references the body points to

Only names and descriptions are sent up front; a body costs context only once it's
used. The SKILL.md format is the one Claude Code and opencode read, so a project's
.claude/skills work here unchanged. Roots, first match wins:

    <workdir>/.kas/skills, <workdir>/.claude/skills, ~/.kas/skills, $KAS_SKILL_DIRS
"""

import os
import pathlib
import re
from dataclasses import dataclass

import yaml

from . import trust

_FRONTMATTER = re.compile(r"\A---[ \t]*\n(.*?)\n---[ \t]*(?:\n|\Z)(.*)\Z", re.S)
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}")
# Local models re-read this listing on every cold prefill, so keep each entry short.
MAX_DESCRIPTION = 300


@dataclass(frozen=True)
class Skill:
    name: str
    description: str
    path: pathlib.Path  # the SKILL.md
    for_model: bool = True  # False: only the user may start it


def split_frontmatter(text: str) -> tuple[dict, str]:
    m = _FRONTMATTER.match(text.replace("\r\n", "\n"))
    if not m:
        return {}, text
    try:
        meta = yaml.safe_load(m.group(1))
    except yaml.YAMLError:
        # "description: Use when: x" is invalid YAML but common in the wild.
        pairs = (ln.split(":", 1) for ln in m.group(1).splitlines() if re.match(r"[\w-]+:", ln))
        meta = {k: v.strip().strip("\"'") for k, v in pairs}
    return (meta if isinstance(meta, dict) else {}), m.group(2)


class SkillStore:
    def __init__(self, workdir, own: pathlib.Path | None = None) -> None:
        self.workdir = pathlib.Path(workdir)
        self.own = own  # the named agent's skills folder: looked in first
        self.reload()

    def roots(self) -> list[pathlib.Path]:
        extra = [p for p in os.environ.get("KAS_SKILL_DIRS", "").split(os.pathsep) if p]
        return [
            *([self.own] if self.own else []),
            self.workdir / ".kas" / "skills",
            self.workdir / ".claude" / "skills",
            trust.user_dir() / "skills",
            *(pathlib.Path(p).expanduser() for p in extra),
        ]

    def reload(self) -> None:
        """Rescan. Done at startup and on request only: the listing is part of the
        tool schemas, and changing those makes the server re-read the whole prompt."""
        self.skills: dict[str, Skill] = {}
        self.problems: list[str] = []
        for root in self.roots():
            for path in sorted(root.glob("*/SKILL.md")):
                try:
                    meta, body = split_frontmatter(path.read_text(encoding="utf-8"))
                except (OSError, UnicodeDecodeError) as exc:
                    self.problems.append(f"{path}: {exc}")
                    continue
                name = str(meta.get("name") or path.parent.name).strip()
                if not NAME.fullmatch(name):
                    self.problems.append(f"{path}: bad skill name {name!r}")
                    continue
                first_line = next((ln.strip("# ") for ln in body.splitlines() if ln.strip()), "")
                text = " ".join(str(meta.get("description") or first_line).split())
                if len(text) > MAX_DESCRIPTION:
                    text = text[: MAX_DESCRIPTION - 1] + "…"
                for_model = str(meta.get("disable-model-invocation", "")).lower() != "true"
                self.skills.setdefault(name, Skill(name, text, path, for_model))

    def for_model(self) -> list[Skill]:
        return [s for s in self.skills.values() if s.for_model]

    def render(self, name: str, args: str = "") -> str | None:
        """The skill's instructions, ready for the model. None if there's no such skill."""
        skill = self.skills.get(name)
        if skill is None:
            return None
        _, body = split_frontmatter(skill.path.read_text(encoding="utf-8"))
        if "$ARGUMENTS" in body:
            body = body.replace("$ARGUMENTS", args)
        elif args:
            body += f"\n\nArguments: {args}"
        return f"[skill: {name} · files in {skill.path.parent.resolve()}]\n\n{body.strip()}"

    def describe(self) -> list[str]:
        rows = [
            f"  /{s.name}{'' if s.for_model else ' (you only)'} — {s.description}"
            for s in self.skills.values()
        ]
        if not rows:
            rows = ["  no skills. Add one at .kas/skills/<name>/SKILL.md or ~/.kas/skills/"]
        return rows + [f"  problem: {p}" for p in self.problems]
