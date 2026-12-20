"""Pure KV-cache reuse arithmetic, extracted from the MLX engine so it can be
unit-tested without a model.

Agent transcripts are append-only, so consecutive requests on the same thread
share a long prefix. We reuse the cached prefix and only process the divergent
tail. The cache itself lives in the engine (it's GPU state); these functions
just decide how much of it is still valid.
"""


def longest_common_prefix(cached: list[int], full: list[int]) -> int:
    """Length of the shared prefix of `cached` and `full`, capped so at least
    one token of `full` is always left to feed through generation (mlx_lm
    requires a non-empty prompt even on a 100%-cached continuation)."""
    if not full:
        return 0
    limit = min(len(cached), len(full) - 1)
    common = 0
    while common < limit and cached[common] == full[common]:
        common += 1
    return common


def cached_tokens(fed: list[int], offset: int | None) -> list[int] | None:
    """The token stream a KV cache really holds, given every token handed to the
    runtime (`fed` = prompt + generated) and the cache's own position count.

    The runtime is the authority. Whether the last generated token was already
    fed back is a lookahead detail that differs between runtimes and versions
    (mlx_lm evaluates one step ahead, llama.cpp doesn't), and guessing wrong
    shifts every later position by one — per turn, cumulatively. None means the
    cache holds something we can't name, so it must not be reused.
    """
    if offset is None:
        return list(fed)  # layers without a position count: trust the runtime fed it all
    if offset > len(fed):
        return None
    return list(fed[:offset])


def join_tail(cached: list[int], tail: list[int], stop_ids) -> list[int] | None:
    """Append a continuation tail to the raw cached stream.

    Dialect tails open with the turn's closing token, because a stop token is
    normally withheld from the cache. When the runtime did feed it, drop the
    tail's copy; when the cache ends in some OTHER stop token, the stream isn't
    the shape the tail was written for, so return None (re-render instead).
    """
    if cached and cached[-1] in stop_ids:
        if not tail or tail[0] != cached[-1]:
            return None
        tail = tail[1:]
    return cached + tail
