"""Context compaction: the decode-speed relief valve.

Long sessions decode slower (full-attention layers read the whole KV cache per
token) and most of the transcript is file content already on disk. Compaction
replaces the transcript with a model-written handoff summary. _should_compact
decides WHEN (by reason); compact_messages does it, reusing the thread's KV
cache so the summary request is a near-instant cache hit, not a re-prefill.
"""

import anthropic

from .. import config
from .context import ContextState
from .prompts import COMPACT_PROMPT, SUBAGENT_HINT, SYSTEM
from .toolspec import SUBAGENT_TOOL, TOOLS


def classify_compaction(ctx: ContextState, input_tokens: int, compact_at: int):
    """Classify the compaction need as ("hard" | "soft" | "none", reason).

    - "hard": context-overflow — must compact NOW, even mid-tool-call (overrides
      the cooldown). Crash/garbage prevention.
    - "soft": decode-rate or absolute-size — an optimization, safe to DEFER to a
      turn boundary so we never interrupt a multi-step write. Respects cooldown.
    - "none": leave it.
    """
    if ctx.context_limit and input_tokens > int(ctx.hard_limit_frac * ctx.context_limit):
        return "hard", f"hard context limit ({input_tokens}/{ctx.context_limit})"
    if ctx.compact_cooldown > 0:
        return "none", ""
    # Relative decode-rate trigger: compact when decode has dropped well below the
    # model's OWN baseline (a growing context slowing it) — not below an absolute
    # tok/s, which mis-fires for an inherently-slow model sitting at its baseline.
    w = ctx.tps_window
    frac = config.COMPACT_TPS_FRAC
    if frac and ctx.tps_valve and ctx.tps_baseline > 0 and len(w) >= 3:
        smoothed = sum(w) / len(w)
        if smoothed < ctx.tps_baseline * frac:
            return (
                "soft",
                f"decode {smoothed:.1f} tok/s < {frac:.0%} of {ctx.tps_baseline:.1f} baseline",
            )
    if compact_at and (input_tokens - ctx.compact_floor) > compact_at:
        return "soft", f"size {input_tokens} tok"
    return "none", ""


def run_compaction(
    client, messages, io, model, ctx: ContextState, input_tokens, reason, **kw
) -> bool:
    """Compact `messages` in place and reset the post-compaction bookkeeping
    (floor / cooldown / decode-rate window). False = the transcript was kept."""
    io.notice(f"[compaction trigger: {reason}]")
    done = compact_messages(client, messages, io, model, input_tokens, **kw)
    # Cool down after a failure too, or a soft trigger would retry on every turn.
    ctx.compact_cooldown = config.COMPACT_COOLDOWN
    if done:
        ctx.compact_floor = len(messages[0]["content"]) // 4 + 1000  # ~tokens + system/tools
        ctx.tps_window.clear()  # post-compaction decode is fast; drop the stale lows
    return done


def _fmt_k(n: int | None) -> str:
    return f"{n / 1000:.0f}k" if n else ("0" if n == 0 else "?")


def ctx_command(ctx: ContextState, arg: str) -> str:
    """Handle `/ctx [<tokens>|max|auto|valve on|valve off]`: show or set the
    compaction policy live. Returns a status line. The hard limit is never
    exceeded — a numeric target is clamped to it."""
    native = ctx.context_limit
    a = (arg or "").strip().lower()
    if a in ("max", "full"):
        ctx.compact_at = 0  # disable the soft size cap
        ctx.tps_valve = False  # disable the decode-speed valve -> ride to the hard limit
    elif a in ("auto", "default", "reset"):
        ctx.compact_at = config.COMPACT_AT
        ctx.tps_valve = True
    elif a in ("valve on", "on"):
        ctx.tps_valve = True
    elif a in ("valve off", "off"):
        ctx.tps_valve = False
    elif a:
        try:
            val = int(float(a[:-1]) * 1000) if a.endswith("k") else int(float(a))
        except ValueError:
            return f"usage: /ctx [<tokens>|max|auto|valve on|valve off] (got {arg.strip()!r})"
        if native:
            val = min(val, int(ctx.hard_limit_frac * native))  # never exceed the hard limit
        ctx.compact_at = max(0, val)
    used = ctx.last_input_tokens
    hard = int(ctx.hard_limit_frac * native) if native else None
    pct = f" ({used * 100 // native}%)" if native and used else ""
    soft = "off" if not ctx.compact_at else _fmt_k(ctx.compact_at)
    return (
        f"context: window {_fmt_k(native) if native else 'unknown'} · "
        f"using ~{_fmt_k(used)}{pct} · hard limit {_fmt_k(hard) if hard else 'n/a'} · "
        f"soft-compact at {soft} · decode-valve {'on' if ctx.tps_valve else 'off'}"
    )


def _summary_request(messages: list) -> list:
    """The transcript plus the compaction prompt, merged into the last user turn
    (keeps the +2-message continuation shape); a new user message otherwise."""
    prompt = {"type": "text", "text": COMPACT_PROMPT}
    if messages and messages[-1].get("role") == "user":
        content = messages[-1]["content"]
        blocks = list(content) if isinstance(content, list) else [{"type": "text", "text": content}]
        return [*messages[:-1], {"role": "user", "content": [*blocks, prompt]}]
    return [*messages, {"role": "user", "content": COMPACT_PROMPT}]


def compact_messages(
    client: anthropic.Anthropic,
    messages: list,
    io,
    model: str,
    tokens_now: int | None = None,
    store=None,
    thread: str | None = None,
    max_tokens: int = 16384,
    tools: list | None = None,
    system: str = f"{SYSTEM}\n\n{SUBAGENT_HINT}",
    persist_kv: bool = True,
) -> bool:
    """Replace the transcript with a model-written handoff summary.

    The summary request reuses the thread's existing KV cache: it sends the
    SAME system + tools as normal turns (so the continuation memo key matches)
    and merges the compaction prompt into the trailing user turn. That makes it a
    near-instant cache hit instead of a full re-prefill of the transcript.

    Returns False, leaving `messages` untouched, when no complete summary came
    back: a long transcript is recoverable, one replaced by nothing is not.
    """
    thread = thread or getattr(store, "id", None) or "main"
    io.notice(
        f"[compacting{f' {tokens_now} tokens' if tokens_now else ''} — "
        "summarizing, then context resets and decode speeds back up…]"
    )
    headers = {"x-agent-thread": thread}
    if persist_kv and getattr(store, "dir", None) is not None:
        headers["x-agent-session-dir"] = str(store.dir)

    def summarize(thinking: dict) -> str:
        """One summary request; "" if it came back empty or cut off."""
        io.stream_started()
        response = None
        announced = False
        try:
            with client.messages.stream(
                model=model,
                max_tokens=max_tokens,  # room for thinking AND the summary
                system=system,
                tools=tools if tools is not None else TOOLS + [SUBAGENT_TOOL],
                thinking=thinking,
                messages=_summary_request(messages),
                extra_headers=headers,
            ) as stream:
                for event in stream:
                    if event.type != "content_block_delta":
                        continue
                    if not announced:
                        io.notice("[step 2/2: writing the handoff summary…]")
                        announced = True
                    # render the whole summary (and its reasoning) dimmed
                    if event.delta.type == "thinking_delta":
                        io.delta("thinking", event.delta.thinking)
                    elif event.delta.type == "text_delta":
                        io.delta("thinking", event.delta.text)
                response = stream.get_final_message()
        finally:
            io.stream_finished(response.usage if response else None)
        if response.stop_reason == "max_tokens":
            return ""  # cut off: whatever it hadn't got to yet would be lost
        return "\n".join(b.text for b in response.content if b.type == "text").strip()

    summary = summarize({"type": "adaptive"})
    if not summary:
        # Usually the whole budget went on reasoning, so ask again without it.
        io.notice("[no complete summary — retrying without thinking]")
        summary = summarize({"type": "disabled"})
    if not summary:
        io.notice("[compaction failed: no complete summary. The full context was kept]")
        return False
    if store is not None:
        path = store.save_compaction(
            messages,
            summary,
            {"model": model, "input_tokens_at_compaction": tokens_now},
        )
        io.notice(f"[original context archived: {path}]")
    messages[:] = [
        {
            "role": "user",
            "content": (
                "[The session context was compacted. Handoff summary of everything "
                f"so far:]\n\n{summary}\n\n[Continue the task from where the summary "
                "leaves off. Files mentioned above are on disk — do NOT re-read whole "
                "files; read only the specific line ranges you need (read_file with "
                "start_line/end_line), and patch with edit_file.]"
            ),
        }
    ]
    io.notice(
        f"[context compacted{f': {tokens_now} tokens → summary' if tokens_now else ''} — "
        "the next turn re-reads only the summary, then stays fast]"
    )
    return True
