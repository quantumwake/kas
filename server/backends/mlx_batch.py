"""Continuous batching for the MLX engine: many conversations, one forward pass.

Making a token means reading every weight from memory once. Serving one request at
a time spends that whole read on a single user, so the second user already waits for
the first to finish. A batch spends it on everybody: each pass makes one token for
every active conversation, and conversations join and leave between passes.

What we add to mlx_lm's BatchGenerator is what kas is about: every conversation keeps
its own KV slot between turns. A turn starts from its slot's cache (only the new tail
is prefilled) and the grown cache goes back into the slot when the turn ends.

Two scheduling rules keep it pleasant for everyone:
  * Short prompts (a follow-up turn) never queue behind long ones; long prompts are
    read one after the other, so the first user isn't held until the last is read.
  * While anybody is receiving tokens, prompts are read in small pieces, and after each
    piece the readers' time is owed in part to the receivers, so no reply slows to a crawl.

Everything here runs on the engine's worker thread, except `cancel` and `stats_for`.
"""

import logging
import os
import queue
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from ..core.cache import cached_tokens
from ..core.ports import GenChunk
from ..core.stops import StopFilter

log = logging.getLogger("kas")

ENABLED = os.environ.get("KAS_BATCH", "1") != "0"
# Most conversations generating at once; more than this wait their turn.
MAX_BATCH = int(os.environ.get("KAS_BATCH_SIZE", "16"))
# Prompt tokens per pass: when nobody is receiving tokens, and when somebody is.
PREFILL_IDLE = int(os.environ.get("KAS_PREFILL_STEP", "512"))
PREFILL_BUSY = int(os.environ.get("KAS_PREFILL_STEP_BUSY", "128"))
# For each second spent reading prompts, this many go to replies already under way.
REPLY_SHARE = float(os.environ.get("KAS_REPLY_SHARE", "0.5"))
SHORT_PROMPT = 256  # up to here, reading several at once beats one after the other
# A turn whose conversation is busy starts afresh if its prompt is no longer than this;
# a longer one waits, because its cache will save more time than the wait costs.
FRESH_PROMPT = 2048
MIN_PIECE = 16  # smaller pieces cost more in passes than they save in padding


@dataclass(eq=False)
class Request:
    """One generate() call on its way through the batch."""

    prompt: list[int]
    max_tokens: int
    sampler: Callable
    stops: StopFilter
    cache_key: str
    persist_dir: str | None = None
    viz: bool = False
    out_q: queue.Queue = field(default_factory=queue.Queue)
    cancel: threading.Event = field(default_factory=threading.Event)
    created: float = field(default_factory=time.time)
    # filled in while it runs
    uid: int | None = None
    slot: dict[str, Any] = field(default_factory=dict)
    detokenizer: Any = None
    cached: int = 0
    unread: int = 0  # prompt tokens still to prefill
    started: float = 0.0
    first_token: float | None = None
    generated: int = 0

    def stats(self) -> dict[str, Any]:
        now = time.time()
        out = {
            "active": True,
            "cached": self.cached,
            "elapsed": round(now - (self.started or self.created), 1),
        }
        if self.first_token is None:
            total = max(len(self.prompt) - self.cached, 0)
            return {**out, "phase": "prefill", "processed": total - self.unread, "total": total}
        return {**out, "phase": "generate", "generated": self.generated, "tps": round(self.tps, 1)}

    @property
    def tps(self) -> float:
        if self.first_token is None or self.generated < 2:
            return 0.0
        return (self.generated - 1) / max(time.time() - self.first_token, 1e-6)


def can_batch(cache: list[Any]) -> bool:
    """Whether every layer's cache can be merged into a batch and taken out again.
    (Quantized caches can't, nor can some models' own cache types.)"""
    return all(hasattr(layer, "merge") for layer in cache)


class Batcher:
    """The set of conversations being generated. `engine` lends us its model, its
    slots and its cache rules; we own the order in which work reaches the GPU."""

    def __init__(self, engine: Any) -> None:
        self._engine = engine
        self._waiting: list[Request] = []
        self._running: dict[int, Request] = {}
        self._gen: Any = None
        self._owed = 0.0  # seconds of token-making owed to turns that are receiving

    @property
    def busy(self) -> bool:
        return bool(self._waiting or self._running)

    # --- callable from any thread -------------------------------------------

    def _live(self) -> list[Request]:
        return [*self._waiting, *list(self._running.values())]

    def cancel(self, thread: str | None = None) -> bool:
        """Stop one conversation and its subagents, or all of them."""
        hit = [
            r
            for r in self._live()
            if thread is None or r.cache_key == thread or r.cache_key.startswith(f"{thread}-sub-")
        ]
        for r in hit:
            r.cancel.set()
        return bool(hit)

    def stats_for(self, thread: str) -> dict[str, Any] | None:
        return next((r.stats() for r in self._live() if r.cache_key == thread), None)

    # --- worker thread ------------------------------------------------------

    def add(self, req: Request) -> None:
        self._waiting.append(req)

    def step(self) -> None:
        """Admit who can start, run one pass, hand out what it produced."""
        try:
            self._drop_cancelled()
            self._admit()
            if not self._running:
                return
            receiving = any(r.first_token is not None for r in self._running.values())
            tokens_only = receiving and self._owed > 0
            # a full batch reads no prompts, so calling it full buys a pass of tokens only
            self._gen.completion_batch_size = 1 if tokens_only else MAX_BATCH
            self._gen.prefill_step_size = self._piece(receiving)
            t0 = time.monotonic()
            read, made = self._gen.next()
            spent = time.monotonic() - t0
            if tokens_only:
                self._owed -= spent
            else:
                self._owed = spent * REPLY_SHARE if receiving and read else 0.0
            for r in read:
                if (req := self._running.get(r.uid)) is not None:
                    done, total = r.progress
                    req.unread = total - done
            for r in made:
                if (req := self._running.get(r.uid)) is not None:
                    self._token(req, r)
        except BaseException as exc:
            # A failed pass leaves the layers of every cache in it out of step, so
            # nothing that was running can be trusted: fail those turns, keep serving.
            self._fail_all(exc)

    def _piece(self, receiving: bool) -> int:
        """Prompt tokens to read in this pass. Never more than the shortest prompt
        still being read, or the others would be padded and cost as much as the long one."""
        unread = [r.unread for r in self._running.values() if r.unread > 0]
        limit = PREFILL_BUSY if receiving else PREFILL_IDLE
        return min(limit, max(min(unread, default=limit), MIN_PIECE))

    def _admit(self) -> None:
        for req in list(self._waiting):
            if len(self._running) >= MAX_BATCH:
                return
            slot = self._engine._slot(req.cache_key)
            if slot.get("busy"):
                # Either this conversation sent two turns at once, or two clients that name
                # no thread began with the same words and only look like one conversation.
                if len(req.prompt) > FRESH_PROMPT:
                    continue
                slot, req.persist_dir = self._engine._new_slot(), None
            cached = self._engine._reuse_cache(slot, req.prompt, plan_only=True)
            unread = len(req.prompt) - cached
            reading_long = any(r.unread > SHORT_PROMPT for r in self._running.values())
            if unread > SHORT_PROMPT and reading_long:
                continue  # one long prompt at a time; short ones may still pass
            self._waiting.remove(req)
            self._start(req, slot)

    def _start(self, req: Request, slot: dict[str, Any]) -> None:
        engine = self._engine
        req.cached = engine._reuse_cache(slot, req.prompt)
        req.unread = len(req.prompt) - req.cached
        req.slot, req.started = slot, time.time()
        req.detokenizer = engine.tokenizer.detokenizer
        if self._gen is None:
            self._gen = engine._new_batch_generator(MAX_BATCH)
        cache, slot["cache"] = slot["cache"], None  # the batch copies it; don't hold it twice
        slot["busy"] = True
        try:
            [req.uid] = self._gen.insert(
                [req.prompt[req.cached :]],
                max_tokens=[req.max_tokens],
                caches=[cache],
                all_tokens=[req.prompt[: req.cached]],
                samplers=[req.sampler],
            )
        except BaseException as exc:
            engine._reset_slot(slot)
            slot["busy"] = False
            req.out_q.put(("error", exc))
            return
        self._running[req.uid] = req

    def _token(self, req: Request, r: Any) -> None:
        req.generated += 1
        if req.first_token is None:
            req.first_token, req.unread = time.time(), 0
        if r.finish_reason != "stop":  # "stop" is the end-of-turn token: no text of its own
            req.detokenizer.add_token(r.token)
        if r.finish_reason is not None:
            req.detokenizer.finalize()
        text = req.stops.feed(req.detokenizer.last_segment)
        viz = self._engine._token_viz(r) if req.viz else None
        if text or viz:
            req.out_q.put(("item", GenChunk(text=text, viz=viz)))
        if r.finish_reason is not None:
            if req.stops.hit is None and (tail := req.stops.flush()):
                req.out_q.put(("item", GenChunk(text=tail)))
            finish = r.finish_reason if req.stops.hit is None else "stop_sequence"
            self._finish(req, r.prompt_cache, r.all_tokens, finish)
        elif req.stops.hit is not None:
            self._take_out(req, "stop_sequence")

    def _drop_cancelled(self) -> None:
        for req in [r for r in self._waiting if r.cancel.is_set()]:
            self._waiting.remove(req)
            req.out_q.put(("item", self._last_chunk(req, "cancelled")))
            req.out_q.put(("done", None))
        for req in [r for r in self._running.values() if r.cancel.is_set()]:
            self._take_out(req, "cancelled")

    def _take_out(self, req: Request, finish: str) -> None:
        """End a turn before the model did. We are between passes, so its cache is whole
        and the next turn can go on from it."""
        held = self._gen.remove([req.uid], return_prompt_caches=True)
        cache, tokens = held.get(req.uid, (None, []))
        self._finish(req, cache, tokens, finish)

    def _finish(self, req: Request, cache: Any, tokens: list[int], finish: str) -> None:
        engine, slot = self._engine, req.slot
        self._running.pop(req.uid, None)
        # Copy out of the batch now: until evaluated, these arrays keep all of it alive.
        engine._mx.eval([layer.state for layer in cache or []])
        held = cached_tokens(list(tokens), engine._cache_offset(cache)) if cache else None
        if held is None:
            engine._reset_slot(slot)
        else:
            slot.update(cache=cache, tokens=held)
            if req.persist_dir:
                engine._persist_kv_delta(req.cache_key, slot, req.persist_dir)
        slot["busy"] = False
        engine._trim_slots()
        req.out_q.put(("item", self._last_chunk(req, finish)))
        req.out_q.put(("done", None))

    def _last_chunk(self, req: Request, finish: str) -> GenChunk:
        fed = len(req.prompt) - req.cached - req.unread
        secs = (req.first_token or time.time()) - (req.started or time.time())
        return GenChunk(
            text="",
            done=True,
            prompt_tokens=len(req.prompt),
            cached_tokens=req.cached,
            generation_tokens=req.generated,
            prompt_tps=fed / secs if secs > 0 else 0.0,
            generation_tps=req.tps,
            peak_memory=self._engine._mx.get_peak_memory() / 1e9,
            finish_reason=finish,
        )

    def _fail_all(self, exc: BaseException) -> None:
        log.error("batch failed; %d running turn(s) lost", len(self._running), exc_info=exc)
        failed = list(self._running.values())
        if not failed:  # it broke while admitting: those turns would only break again
            failed, self._waiting = self._waiting, []
        self._running.clear()
        self.close()
        for req in failed:
            if req.slot:
                self._engine._reset_slot(req.slot)
                req.slot["busy"] = False
            req.out_q.put(("error", exc))

    def settle(self) -> None:
        """Wait for the pass that is computed ahead, before another model may use the GPU."""
        if self._gen is not None:
            self._engine._mx.synchronize(self._gen.stream)

    def close(self, reason: Exception | None = None) -> None:
        """Forget the generator (it holds the model). Turns still here end with `reason`."""
        while reason and self.busy:
            self._fail_all(reason)
        gen, self._gen = self._gen, None
        if gen is not None:
            gen.close()
