"""Tests for the compaction policy: the hard/soft classifier (which decides
what may fire mid-tool-call vs what defers to a turn boundary) and the /ctx
command. No model/server needed.

Run:  uv run python tests/test_compaction.py
"""

import pathlib
import sys
import tempfile
import types

sys.path.insert(0, ".")

from agent import config
from agent.adapters.storage.filesystem import SessionStore
from agent.core.compaction import classify_compaction, compact_messages, ctx_command, run_compaction
from agent.core.context import ContextState


def state(tps_window=(), **kw) -> ContextState:
    kw.setdefault("context_limit", 100_000)
    s = ContextState(**kw)
    s.tps_window.extend(tps_window)
    return s


# ---------------------------------------------------------------------------
# classify_compaction
# ---------------------------------------------------------------------------

# Hard overflow: past 0.85 * context_limit -> "hard", even with cooldown active.
r = state(context_limit=100_000, compact_cooldown=5)
level, _ = classify_compaction(r, 90_000, compact_at=200_000)
assert level == "hard", level

# Below the hard limit, cooldown suppresses soft triggers.
r = state(context_limit=100_000, compact_cooldown=3, tps_window=[1.0, 1.0])
assert classify_compaction(r, 10_000, 5_000)[0] == "none"

# Relative decode trigger: smoothed tps below frac * baseline (>=3 samples) -> soft.
r = state(context_limit=100_000, tps_baseline=20.0, tps_window=[5, 5, 5])
assert classify_compaction(r, 10_000, compact_at=0)[0] == "soft"  # 5 < 0.55*20

# The bug it fixes: an inherently-slow model AT its baseline must NOT trigger.
r = state(context_limit=100_000, tps_baseline=8.0, tps_window=[7.7, 7.7, 7.7])
assert classify_compaction(r, 26_000, compact_at=0)[0] == "none"  # 7.7 > 0.55*8

# No baseline learned yet -> the decode trigger is skipped entirely.
r = state(context_limit=100_000, tps_baseline=0.0, tps_window=[1, 1, 1])
assert classify_compaction(r, 10_000, compact_at=0)[0] == "none"

# ...and a real slowdown only compacts when the valve is on.
r = state(context_limit=100_000, tps_baseline=20.0, tps_window=[2, 2, 2], tps_valve=False)
assert classify_compaction(r, 10_000, compact_at=0)[0] == "none"

# Size cap: grown past compact_at over the floor -> soft.
r = state(context_limit=1_000_000, compact_floor=1_000, tps_window=[99, 99])
assert classify_compaction(r, 60_000, compact_at=50_000)[0] == "soft"
# ...and compact_at=0 disables the size trigger.
assert classify_compaction(r, 60_000, compact_at=0)[0] == "none"

# Plenty of room, fast decode -> nothing.
r = state(context_limit=100_000, tps_window=[99, 99])
assert classify_compaction(r, 5_000, compact_at=50_000)[0] == "none"
print("classify_compaction: OK")


# ---------------------------------------------------------------------------
# ctx_command
# ---------------------------------------------------------------------------

# /ctx max -> ride to the hard limit: size cap off + decode valve off.
r = state(context_limit=262_000, last_input_tokens=48_000)
out = ctx_command(r, "max")
assert r.compact_at == 0 and r.tps_valve is False, (r.compact_at, r.tps_valve)
assert "decode-valve off" in out, out

# /ctx auto -> restore defaults.
out = ctx_command(r, "auto")
assert r.compact_at == config.COMPACT_AT and r.tps_valve is True

# numeric target, clamped to the hard limit (0.85 * 262k ~= 222k).
ctx_command(r, "500000")
assert r.compact_at == int(0.85 * 262_000), r.compact_at
# a sane value passes through; "k" suffix supported.
ctx_command(r, "120k")
assert r.compact_at == 120_000, r.compact_at

# valve toggles.
ctx_command(r, "valve off")
assert r.tps_valve is False
ctx_command(r, "valve on")
assert r.tps_valve is True

# bad input is reported, not crashed, and leaves state intact.
before = r.compact_at
out = ctx_command(r, "banana")
assert "usage:" in out and r.compact_at == before, out

# status line shape (no-arg query).
out = ctx_command(r, "")
assert "window" in out and "using" in out and "hard limit" in out, out
print("ctx_command: OK")


# ---------------------------------------------------------------------------
# compact_messages: never trade the transcript for an incomplete summary
# ---------------------------------------------------------------------------


class Client:
    """Replies to each messages.stream() with the next (text, stop_reason)."""

    def __init__(self, *replies) -> None:
        self.replies, self.calls = list(replies), []
        self.messages = self

    def stream(self, **kw):
        self.calls.append(kw)
        text, stop = self.replies.pop(0)
        msg = types.SimpleNamespace(
            content=[types.SimpleNamespace(type="text", text=text)] if text else [],
            stop_reason=stop,
            usage=None,
        )

        class Stream:
            __enter__ = lambda s: s  # noqa: E731
            __exit__ = lambda s, *a: False  # noqa: E731
            __iter__ = lambda s: iter(())  # noqa: E731
            get_final_message = lambda s: msg  # noqa: E731

        return Stream()


io = types.SimpleNamespace(
    notice=lambda t: None,
    delta=lambda *a: None,
    stream_started=lambda: None,
    stream_finished=lambda u: None,
)
ORIGINAL = [{"role": "user", "content": "build it"}, {"role": "assistant", "content": "ok"}]

for bad in (("", "end_turn"), ("half a summ", "max_tokens")):
    msgs, client = list(ORIGINAL), Client(bad, bad)
    ctx = state()
    assert run_compaction(client, msgs, io, "m", ctx, 10, "size") is False
    assert msgs == ORIGINAL, msgs  # kept, not replaced by nothing
    assert [c["thinking"]["type"] for c in client.calls] == ["adaptive", "disabled"]
    assert ctx.compact_cooldown == config.COMPACT_COOLDOWN  # no retry on every turn
print("failed compaction keeps the transcript: OK")

store = SessionStore(pathlib.Path(tempfile.mkdtemp()))
msgs, client = list(ORIGINAL), Client(("", "max_tokens"), ("All done but tests.", "end_turn"))
assert compact_messages(client, msgs, io, "m", store=store, persist_kv=False) is True
assert len(msgs) == 1 and "All done but tests." in msgs[0]["content"]
assert client.calls[0]["extra_headers"] == {"x-agent-thread": store.id}  # /kv off honoured
assert list(store.dir.glob("compaction-01.json")), "original transcript archived"
print("retry without thinking, archive, /kv off: OK")

print("all compaction tests passed")
