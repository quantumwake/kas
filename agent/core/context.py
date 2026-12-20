"""ContextState — what one agent knows about its own context window.

Decode-speed samples, prompt size, compaction policy and its cooldown describe a
single message list. They live here rather than on the tool runner because a
subagent SHARES the parent's runner (same shell, same workspace) but has its own
transcript: with the state on the runner, a subagent's short fast turns reset the
parent's baseline and its prompt size showed up as the parent's in /ctx.
"""

from collections import deque
from dataclasses import dataclass, field

from .. import config

# Fraction of the model's native window past which we MUST compact, even in the
# middle of a tool-calling sequence — sailing past the trained positions yields
# garbage. This is the hard ceiling; everything else is deferrable.
HARD_LIMIT_FRAC = 0.85


@dataclass
class ContextState:
    context_limit: int | None = None  # the model's native window (overflow safety)
    compact_at: int = field(default_factory=lambda: config.COMPACT_AT)  # soft size cap, 0 = off
    tps_valve: bool = True  # decode-speed relief valve on/off
    hard_limit_frac: float = HARD_LIMIT_FRAC
    tps_window: deque = field(default_factory=lambda: deque(maxlen=4))  # recent decode tok/s
    tps_baseline: float = 0.0  # learned low-context decode rate (the relative trigger)
    # Size right after the last compaction. Auto-compaction triggers on GROWTH past
    # this, or the post-compaction re-reads would immediately re-trigger it.
    compact_floor: int = 0
    compact_cooldown: int = 0  # turns before a soft compaction may fire again
    last_input_tokens: int = 0  # most recent prompt size, for /ctx

    def for_subagent(self) -> "ContextState":
        """A fresh state for a child: same window, bounded by rounds, not by size."""
        return ContextState(
            context_limit=self.context_limit,
            compact_at=0,
            tps_valve=self.tps_valve,
            hard_limit_frac=self.hard_limit_frac,
        )

    def record_turn(self, input_tokens: int, decode_tps: float) -> None:
        self.last_input_tokens = input_tokens
        self.tps_window.append(decode_tps)
        # Learn the model's own peak smoothed rate, so the trigger reacts to a
        # RELATIVE slowdown, not to an absolute tok/s.
        if len(self.tps_window) >= 2:
            smoothed = sum(self.tps_window) / len(self.tps_window)
            self.tps_baseline = max(self.tps_baseline, smoothed)

    def model_changed(self, context_limit: int | None) -> None:
        """A different model is serving: forget its predecessor's speed and window."""
        self.tps_baseline = 0.0
        self.tps_window.clear()
        if context_limit:
            self.context_limit = context_limit
