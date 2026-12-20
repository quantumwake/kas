"""The tool-execution port: how the core loop runs a tool call and checkpoints
the workspace. Adapter: ToolRunner.
"""

from typing import Protocol, runtime_checkable

from ..core.context import ContextState


@runtime_checkable
class ToolExecutor(Protocol):
    # opt-in capabilities the loop reads to decide which tool schemas to send
    net: bool
    rag: bool
    art: bool
    persist_kv: bool  # ask the server to persist this session's KV (/kv)
    ctx: ContextState  # the main agent's context/compaction state

    def run(self, name: str, args: dict) -> tuple[str, bool]:
        """Execute a tool; return (output, is_error)."""
        ...

    def checkpoint(self, label: str) -> str | None:
        """Commit this turn's workspace changes; return the short sha or None."""
        ...
