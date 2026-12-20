"""Where the core consults the user's hooks. What a hook IS (a shell command) is
the adapter's business; this decides what its verdict means for the loop.
"""

import json

from ..ports.hooks import Hooks

# A Stop hook that always objects would otherwise keep the agent working forever.
MAX_STOP_BLOCKS = 3


def admit_prompt(hooks: Hooks, io, text: str) -> str | None:
    """Pass a user message through UserPromptSubmit. Returns the text to send (with
    any context the hooks added), or None when a hook refused it."""
    v = hooks.run("UserPromptSubmit", prompt=text)
    if v.decision == "deny":
        io.notice(f"[prompt blocked by a hook: {v.reason or 'no reason given'}]")
        return None
    return f"{text}\n\n[hook context]\n{v.context}" if v.context else text


def run_tool(
    hooks: Hooks, io, name: str, args: dict, execute, call_id: str = ""
) -> tuple[str, bool]:
    """Run one tool call between its PreToolUse and PostToolUse hooks.

    `execute(args, approved)` does the work; approved=True means a hook (or the
    user, when a hook asked) already cleared it, so it needn't prompt again."""
    call = {"subject": name, "tool_name": name, "tool_use_id": call_id}
    pre = hooks.run("PreToolUse", **call, tool_input=args)
    if pre.decision == "deny":
        return f"blocked by a hook: {pre.reason or 'no reason given'}", True
    if pre.tool_input is not None:
        args = pre.tool_input
    approved = pre.decision == "allow"
    if pre.decision == "ask":
        detail = f"{name} {json.dumps(args, ensure_ascii=False)[:300]}"
        answer = io.confirm(f"{detail}  ({pre.reason})" if pre.reason else detail)
        if answer not in ("y", "yes", "a", "always"):
            return "a hook asked for confirmation and the user declined", True
        approved = True
    output, is_error = execute(args, approved)
    post = hooks.run(
        "PostToolUse",
        **call,
        tool_input=args,
        tool_response={"output": output, "is_error": is_error},
    )
    notes = [pre.context, post.context, post.reason if post.decision == "deny" else ""]
    for note in filter(None, notes):
        output += f"\n\n[hook] {note}"
    return output, is_error
