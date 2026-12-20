"""HookRunner — runs the user's shell hooks. Adapter for the Hooks port.

The settings shape and the command protocol follow Claude Code, so a hook script
mostly carries over (tool names are kas's own: bash, write_file, apply_patch, …):

    {"hooks": {"PreToolUse": [
        {"matcher": "bash|write_file",
         "hooks": [{"type": "command", "command": "./check.sh", "timeout": 30}]}]}}

~/.kas/settings.json may also set variables for hooks and the agent's shell; a value
can refer to $KAS_SESSION_ID:  {"env": {"MY_SESSION": "$KAS_SESSION_ID"}}

The command gets the event as JSON on stdin. Exit 0 = fine, and stdout may carry a
JSON verdict; exit 2 = block, with stderr as the reason; anything else (a timeout
too) is a broken hook: the user sees a warning and the action goes ahead.
"""

import json
import os
import pathlib
import re
import signal
import subprocess
from dataclasses import dataclass

from ..config import _truncate
from ..ports.hooks import Verdict
from . import trust

EVENTS = ("SessionStart", "UserPromptSubmit", "PreToolUse", "PostToolUse", "Stop", "SessionEnd")
# Events whose plain stdout is meant for the model (elsewhere it's just logging).
_STDOUT_IS_CONTEXT = ("SessionStart", "UserPromptSubmit")
_RANK = {"": 0, "allow": 1, "ask": 2, "deny": 3}
DEFAULT_TIMEOUT = 60.0


@dataclass(frozen=True)
class Hook:
    event: str
    matcher: str
    command: str
    timeout: float
    source: pathlib.Path

    def matches(self, subject: str) -> bool:
        if self.matcher in ("", "*"):
            return True
        return re.fullmatch(self.matcher, subject, re.IGNORECASE) is not None


def parse_settings(raw: bytes, source: pathlib.Path) -> tuple[list[Hook], list[str]]:
    """(hooks, problems). One bad entry is reported and skipped, not fatal."""
    try:
        table = json.loads(raw).get("hooks") or {}
        items = [(event, group) for event, groups in table.items() for group in groups]
    except (ValueError, AttributeError, TypeError) as exc:
        return [], [f"{source}: unreadable ({exc})"]
    hooks, problems = [], []
    for event, group in items:
        try:
            if event not in EVENTS:
                raise ValueError(f"kas has no {event!r} event")
            matcher = group.get("matcher") or ""
            re.compile(matcher)
            for h in group["hooks"]:
                if h.get("type", "command") != "command":
                    raise ValueError(f"unsupported hook type {h['type']!r}")
                timeout = float(h.get("timeout") or DEFAULT_TIMEOUT)
                hooks.append(Hook(event, matcher, str(h["command"]), timeout, source))
        except (ValueError, KeyError, TypeError, AttributeError, re.error) as exc:
            problems.append(f"{source}: {event}: {type(exc).__name__}: {exc}")
    return hooks, problems


def parse_env(raw: bytes) -> dict[str, str]:
    """The "env" table ({} when absent or malformed; parse_settings reports bad JSON)."""
    try:
        table = json.loads(raw).get("env") or {}
        return {str(k): str(v) for k, v in table.items()}
    except (ValueError, AttributeError):
        return {}


class HookRunner:
    def __init__(self, workdir, io, session_id: str = "") -> None:
        self.workdir = pathlib.Path(workdir)
        self.io = io
        self.session_id = session_id
        self._started = False
        self.reload()

    def reload(self) -> None:
        """(Re)read the settings files. They're read once, not per event: otherwise
        the agent could rewrite the rules in the middle of its own session."""
        self.hooks: list[Hook] = []
        self.problems: list[str] = []
        self.untrusted: tuple[pathlib.Path, bytes] | None = None  # awaiting approval
        self.env: dict[str, str] = {}  # from the user's own file only
        self.pending: list[Hook] = []  # what those untrusted bytes would run
        mine, project = trust.user_settings(), trust.project_settings(self.workdir)
        for path in dict.fromkeys((mine, project)):  # the same file when workdir is ~
            try:
                raw = path.read_bytes()
            except OSError:
                continue
            hooks, problems = parse_settings(raw, path)
            self.problems += problems
            if path == mine:
                self.env = parse_env(raw)
            if hooks and path != mine and not trust.is_trusted(path, raw):
                self.untrusted, self.pending = (path, raw), hooks
            else:
                self.hooks += hooks

    def trust_project(self) -> bool:
        """Approve the project's hooks as last shown. False if none were waiting."""
        if self.untrusted is None:
            return False
        trust.trust(*self.untrusted)
        self.reload()
        return True

    def warnings(self) -> list[str]:
        """What the user should hear at startup."""
        out = [f"hooks: {p}" for p in self.problems]
        if self.untrusted:
            out.append(
                f"hooks: this project defines {len(self.pending)} hook(s) that are NOT active. "
                "Review them with /hooks (or: kas hooks), then approve with /hooks trust"
            )
        return out

    def describe(self) -> list[str]:
        def row(h: Hook) -> str:
            return f"  {h.event} {h.matcher or '*'} → {h.command}"

        out = [row(h) for h in self.hooks] or ["  no active hooks"]
        if self.untrusted:
            out.append(f"not trusted yet ({self.untrusted[0]}):")
            out += [row(h) for h in self.pending]
        return out + [f"  problem: {p}" for p in self.problems]

    def child_env(self) -> dict[str, str]:
        """The environment for hooks and for the agent's shell commands."""
        base = {
            **os.environ,
            "KAS_SESSION_ID": self.session_id,
            "KAS_PROJECT_DIR": str(self.workdir),
        }
        sid = self.session_id
        return {**base, **{k: v.replace("$KAS_SESSION_ID", sid) for k, v in self.env.items()}}

    def end_session(self) -> None:
        """Tell the hooks the session is over (once, and only if it ever began)."""
        if self._started:
            self._started = False
            self.run("SessionEnd", reason="exit")

    # -- running ---------------------------------------------------------------

    def run(self, event: str, *, subject: str = "", **payload) -> Verdict:
        merged = Verdict()
        if event == "UserPromptSubmit" and not self._started:
            self._started = True  # the first prompt is when a session really begins
            merged.context = self.run("SessionStart", source="startup").context
        for hook in self.hooks:
            if hook.event != event or not hook.matches(subject):
                continue
            v = self._run_one(hook, payload)
            if _RANK[v.decision] > _RANK[merged.decision]:
                merged.decision, merged.reason = v.decision, v.reason
            if v.tool_input is not None:
                merged.tool_input = v.tool_input
                payload = {**payload, "tool_input": v.tool_input}  # the next hook sees it
            merged.context = "\n".join(filter(None, (merged.context, v.context)))
            if merged.decision == "deny":
                break
        return merged

    def _run_one(self, hook: Hook, payload: dict) -> Verdict:
        event = {
            "hook_event_name": hook.event,
            "session_id": self.session_id,
            "cwd": str(self.workdir),
            **payload,
        }
        proc = subprocess.Popen(
            hook.command,
            shell=True,
            cwd=self.workdir,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,  # so a timeout can stop its children too
            env=self.child_env(),
        )
        try:
            data = json.dumps(event, ensure_ascii=False, default=str).encode()
            raw_out, raw_err = proc.communicate(data, timeout=hook.timeout)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.communicate()
            self.io.notice(f"[hook timed out after {hook.timeout:g}s: {hook.command}]")
            return Verdict()
        out, err = (b.decode("utf-8", "replace").strip() for b in (raw_out, raw_err))
        if proc.returncode == 2:
            return Verdict(decision="deny", reason=_truncate(err or out))
        if proc.returncode != 0:
            self.io.notice(
                f"[hook failed (exit {proc.returncode}): {hook.command}: {(err or out)[:200]}]"
            )
            return Verdict()
        return self._parse(hook, out)

    def _parse(self, hook: Hook, out: str) -> Verdict:
        """Read a successful hook's stdout: a JSON verdict, or plain text."""
        try:
            data = json.loads(out) if out.startswith("{") else None
        except ValueError:
            data = None
        if not isinstance(data, dict):
            return Verdict(context=_truncate(out) if hook.event in _STDOUT_IS_CONTEXT else "")
        spec = data.get("hookSpecificOutput")
        spec = spec if isinstance(spec, dict) else {}
        decision = spec.get("permissionDecision") or ""
        reason = spec.get("permissionDecisionReason") or data.get("reason") or ""
        if data.get("decision") == "block":
            decision = "deny"
        if decision not in _RANK:
            self.io.notice(f"[hook gave an unknown decision {decision!r}: {hook.command}]")
            decision = ""
        new_input = spec.get("updatedInput")
        return Verdict(
            decision=decision,
            reason=_truncate(str(reason)),
            context=_truncate(str(spec.get("additionalContext") or "")),
            tool_input=new_input if isinstance(new_input, dict) else None,
        )
