"""Incremental stop-string matching, shared by every backend.

A stop string can arrive split across tokens, so text that MIGHT be the start of
one must be held back until the next token settles it. Emitting eagerly and
trimming afterwards can't work on a stream: the first half has already been sent.
"""


class StopFilter:
    """feed() returns the text that is safe to emit now; `hit` is the stop string
    that matched (None until then). After a hit, everything else is swallowed."""

    def __init__(self, stops) -> None:
        self._stops = tuple(s for s in stops if s)
        self._held = ""
        self.hit: str | None = None

    def feed(self, text: str) -> str:
        if self.hit is not None:
            return ""
        if not self._stops:
            return text
        buf = self._held + text
        found = [(i, s) for s in self._stops if (i := buf.find(s)) != -1]
        if found:
            cut, self.hit = min(found)
            self._held = ""
            return buf[:cut]
        hold = max(self._partial(buf, s) for s in self._stops)
        safe = len(buf) - hold
        self._held = buf[safe:]
        return buf[:safe]

    def flush(self) -> str:
        """The held-back tail, once generation ended without completing a stop."""
        out, self._held = self._held, ""
        return out

    @staticmethod
    def _partial(buf: str, stop: str) -> int:
        """Length of the longest suffix of `buf` that is a proper prefix of `stop`."""
        for k in range(min(len(stop) - 1, len(buf)), 0, -1):
            if buf.endswith(stop[:k]):
                return k
        return 0
