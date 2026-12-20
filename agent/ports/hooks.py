"""The hooks port: user-defined checks the core runs around prompts, tool calls
and the end of a turn. Adapter: HookRunner (shell commands from settings.json).
"""

from dataclasses import dataclass
from typing import Literal, Protocol, runtime_checkable


@dataclass
class Verdict:
    """What the hooks for one event decided, merged (the strictest answer wins)."""

    decision: Literal["", "allow", "ask", "deny"] = ""  # "" = no opinion
    reason: str = ""  # shown to the model on a deny, to the user on an ask
    context: str = ""  # extra text for the model
    tool_input: dict | None = None  # a replacement for the tool's arguments


@runtime_checkable
class Hooks(Protocol):
    def run(self, event: str, *, subject: str = "", **payload) -> Verdict:
        """Run every hook registered for `event` whose matcher accepts `subject`."""
        ...


class NoHooks:
    """Nothing configured."""

    def run(self, event: str, *, subject: str = "", **payload) -> Verdict:
        return Verdict()
