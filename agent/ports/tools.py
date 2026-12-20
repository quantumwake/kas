"""The tool-execution port: how the core loop runs a tool call and checkpoints
the workspace. Adapter: ToolRunner.
"""

from typing import Protocol, runtime_checkable

from ..core.context import ContextState
from .hooks import Hooks


@runtime_checkable
class ToolExecutor(Protocol):
    # opt-in capabilities the loop reads to decide which tool schemas to send
    net: bool
    rag: bool
    art: bool
    persist_kv: bool  # ask the server to persist this session's KV (/kv)
    hooks: Hooks  # the user's checks around tool calls
    ctx: ContextState  # the main agent's context/compaction state

    def skills_for_model(self) -> list:
        """Skills to offer the model (each with a name and a description)."""
        ...

    def run(self, name: str, args: dict, approved: bool = False) -> tuple[str, bool]:
        """Execute a tool; return (output, is_error). approved: already cleared by
        a hook, so don't ask the user again."""
        ...

    def checkpoint(self, label: str) -> str | None:
        """Commit this turn's workspace changes; return the short sha or None."""
        ...
