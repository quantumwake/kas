"""The MLX backend: an EngineLike adapter for Apple-silicon GPUs via mlx_lm.

This is ONE backend behind the EngineLike port (see server/core/ports.py and the
server/backends/ factory). A llama.cpp/GGUF, CUDA, or ROCm backend is a sibling
module implementing the same protocol — nothing MLX-specific leaks past this file
or the dialect it picks. All MLX work runs on one dedicated thread:

MLX GPU streams are bound to the thread that creates them, and FastAPI serves
sync endpoints from a thread pool — so generation must never run on whichever
pool thread happens to handle the request ("There is no Stream(gpu, 1) in
current thread"). A single worker thread performs the mlx_lm import, the model
load, and every generation. Conversations share that thread through one batch
(mlx_batch.py): each pass makes a token for all of them. Models whose caches can't
be batched take turns instead, one whole request at a time.

Why this backend is one cohesive module (not split like the agent's tui/ package):
every operation here — load, slot/KV-cache management, generation, on-disk KV
persistence — runs on that one worker thread and shares state that only exists
there: the mlx_lm functions bound as instance attrs in _worker (self._mx,
self._KVCache, self._make_prompt_cache, self._stream_generate, …) and the
per-thread cache slots (self._slots). The pieces are read together and mutate the
same thread-local state, so one file aids reasoning; splitting would scatter
intimately-coupled code for no gain. Public surface = the EngineLike protocol
(tokenize/encode/generate/swap/cache_snapshot/rehydrate + stats); `_`-prefixed is
worker-internal. Backend-neutral types (GenChunk) live in core.ports, not here.
"""

import logging
import os
import queue
import threading
import time
from collections.abc import Callable, Iterator
from typing import Any

from ..core.cache import cached_tokens, longest_common_prefix
from ..core.ports import GenChunk
from ..core.stops import StopFilter
from ._gpu import GPU_LOCK as _GPU_LOCK
from ._gpu import SERIALIZE as _SERIALIZE_GPU
from .mlx_batch import ENABLED as BATCHING
from .mlx_batch import Batcher, Request, can_batch

log = logging.getLogger("kas")

# Quantize the KV cache past this many tokens (full-attention layers dominate
# decode cost at long context; 8-bit KV halves their memory traffic with
# near-lossless quality). This compresses cache precision — it never drops
# or truncates context. Set KAS_KV_BITS="" to disable.
KV_BITS = int(os.environ.get("KAS_KV_BITS", "8") or 0) or None
KV_GROUP_SIZE = 64
# Finished turns keep their KV cache, so the next one reads only what's new. We keep up
# to MAX_CACHE_SLOTS conversations within a memory budget, and a few whatever they weigh.
MAX_CACHE_SLOTS = int(os.environ.get("KAS_CACHE_SLOTS", "64"))
MIN_CACHE_SLOTS = min(4, MAX_CACHE_SLOTS)
CACHE_GB = float(os.environ.get("KAS_CACHE_GB", "0"))  # 0 = an eighth of the GPU's memory
# Below this, decode is fast anyway — keep full precision.
QUANTIZED_KV_START = int(os.environ.get("KAS_KV_START", "8192"))
# Emit a keep-alive chunk if the worker produces nothing for this long, so a
# long prefill (or a slow first token) never leaves the HTTP stream silent and
# trips the client's read timeout.
PING_SECONDS = float(os.environ.get("KAS_PING_SECONDS", "5"))

# _GPU_LOCK / _SERIALIZE_GPU are the process-wide GPU serialization primitives,
# SHARED with every other backend (incl. the VLM engine) via _gpu.py — so text and
# vision models can't submit overlapping Metal command buffers and trip the GPU
# watchdog. Prefill chunk size handed to mlx_lm — smaller buffers are safer.
PREFILL_STEP = int(os.environ.get("KAS_PREFILL_STEP", "512"))


# How long one model may keep the GPU while another resident model waits for it.
GPU_TURN_SECONDS = 1.0
_CLOSE = object()


class _Cancelled(Exception):
    """Raised from the prefill progress callback to abort an in-flight job.
    Prefill emits no tokens, so checking a flag between yields can't interrupt
    it — raising from the callback mlx_lm invokes during prefill can."""


class MlxEngine:
    def __init__(self, model_id: str) -> None:
        self.model_id = model_id
        self._jobs: queue.Queue[Any] = queue.Queue()  # a Request, a job tuple, or _CLOSE
        self._batch = Batcher(self)
        self._batchable = False
        self._active_cancel: threading.Event | None = None  # in-flight job's cancel flag
        self._ready = threading.Event()
        self._load_error: BaseException | None = None
        # Live generation stats, readable from any thread (GET /v1/stats).
        self.stats: dict[str, Any] = {"active": False}
        # Keep-alive ping bookkeeping (so clients can see pings are flowing).
        self.ping_count = 0
        self.last_ping_ts = 0.0  # time.monotonic() of the most recent ping
        self._thread = threading.Thread(target=self._worker, name="mlx-worker", daemon=True)
        self._thread.start()
        self._ready.wait()
        if self._load_error is not None:
            raise self._load_error

    # --- worker thread ----------------------------------------------------

    def _worker(self) -> None:
        try:
            # First mlx_lm import must happen on this thread so its GPU
            # generation stream is registered here. Gate it: MLX is Apple-Silicon
            # only (Metal/Accelerate), so on the wrong host — or if the optional
            # mlx-lm isn't installed — surface a clear, actionable error instead
            # of a bare ImportError from deep in the stack. (make_engine already
            # platform-checks before constructing us; this guards direct use.)
            try:
                import mlx.core as mx
                from mlx_lm import load, stream_generate
                from mlx_lm.generate import BatchGenerator
                from mlx_lm.models.cache import (
                    KVCache,
                    can_trim_prompt_cache,
                    make_prompt_cache,
                    trim_prompt_cache,
                )
                from mlx_lm.sample_utils import make_sampler
            except ImportError as exc:
                raise RuntimeError(
                    f"the MLX backend requires Apple Silicon (macOS/arm64) with mlx-lm "
                    f"installed, but importing it failed: {exc}. On other hardware run "
                    "the agent against a remote --base-url, or select a non-MLX backend "
                    "(KAS_BACKEND)."
                ) from exc

            self._KVCache = KVCache
            self._BatchGenerator = BatchGenerator
            self._stream_generate = stream_generate
            self._make_sampler = make_sampler
            self._make_prompt_cache = make_prompt_cache
            self._can_trim = can_trim_prompt_cache
            self._trim = trim_prompt_cache
            self._load = load
            self._mx = mx  # for KV-cache delta (de)serialization on this thread
            # One KV-cache slot per conversation thread (main + each subagent),
            # so switching threads restores that thread's cache instead of
            # resetting. LRU-bounded — local single GPU, only a few live at once.
            self._slots: dict[str, dict[str, Any]] = {}
            self._slot_order: list[str] = []
            mx.set_default_device(mx.gpu)
            # Pin weights in the GPU working set so macOS can't page them out
            # under memory pressure (matters for the 33 GB 8-bit quant).
            limit = mx.device_info()["max_recommended_working_set_size"]
            mx.set_wired_limit(limit)
            self._cache_budget = CACHE_GB * 1e9 or limit / 8
            log.info("device: %s (metal=%s)", mx.default_device(), mx.metal.is_available())
            self._load_model(self.model_id)
        except BaseException as exc:
            self._load_error = exc
            self._ready.set()
            return
        self._ready.set()

        self._serve()

    def _serve(self) -> None:
        """The worker's loop: one pass of the batch at a time, taking in new work
        between passes. Jobs that need the model to themselves (a swap, or a turn on
        the unbatched path) wait until the batch has drained, and hold up new turns
        meanwhile so they do get their go."""
        batch, exclusive, quick = self._batch, None, None
        locked, since = False, 0.0
        while True:
            if not exclusive:
                try:
                    job = self._jobs.get(block=not batch.busy)
                except queue.Empty:
                    job = None
                if job is _CLOSE:  # exit so this engine can be GC'd
                    batch.close(RuntimeError("the model was unloaded"))
                    self._model = self._tokenizer = self._slots = None
                    return
                if isinstance(job, Request):
                    batch.add(job)
                    continue  # collect everyone who is here before the next pass
                if job and job[3]:
                    exclusive = job
                elif job:
                    quick = job  # doesn't touch the batch: fits between two passes
            # Hold the process-wide GPU lock across passes, so two resident models can't
            # submit overlapping Metal command buffers (the GPU watchdog aborts the whole
            # process), but let go now and then or the other model would never get a turn.
            if _SERIALIZE_GPU and not locked:
                _GPU_LOCK.acquire()
                locked, since = True, time.monotonic()
            try:
                if quick:
                    self._run_job(quick)
                    quick = None
                elif batch.busy:
                    batch.step()
                    self.stats = self._batch_stats()
                elif exclusive:
                    batch.close()
                    self._run_job(exclusive)
                    exclusive = None
            finally:
                idle = not batch.busy and not exclusive
                if locked and (idle or time.monotonic() - since > GPU_TURN_SECONDS):
                    batch.settle()
                    _GPU_LOCK.release()
                    locked = False
                    if not idle:
                        time.sleep(0.001)  # a plain Lock isn't fair: let a waiter in

    def _batch_stats(self) -> dict[str, Any]:
        live = self._batch._live()
        if not live:
            return {"active": False}
        return {**live[0].stats(), "requests": len(live)}

    def stats_for(self, thread: str) -> dict[str, Any]:
        """One conversation's progress, for its own keep-alive pings."""
        return self._batch.stats_for(thread) or self.stats

    def _new_batch_generator(self, size: int):
        return self._BatchGenerator(
            self.model,
            stop_tokens=[[t] for t in self.stop_token_ids],
            completion_batch_size=size,
            prefill_batch_size=size,
            prefill_step_size=PREFILL_STEP,
        )

    def _run_job(self, job: tuple[queue.Queue, threading.Event, Callable, bool]) -> None:
        out_q, cancel, produce, _alone = job
        self._active_cancel = cancel  # exposed to request_cancel() + on_prefill
        items = produce()
        try:
            for item in items:
                if cancel.is_set():
                    break
                out_q.put(("item", item))
            items.close()  # run its cleanup HERE, while we still hold the GPU
            out_q.put(("done", None))
        except BaseException as exc:  # propagate to the consumer
            out_q.put(("error", exc))
        finally:
            self._active_cancel = None

    def close(self) -> None:
        """Stop the worker and drop model references so the registry can evict this
        engine and free its GPU memory. Best-effort; safe to call more than once."""
        try:
            self._jobs.put(_CLOSE)  # sentinel breaks the worker loop
        except Exception:
            pass

    def _load_model(self, model_id: str) -> None:
        """Worker-thread only: load (or swap to) a model and reset all state."""
        from ..prompting import detect_dialect

        log.info("loading %s ...", model_id)
        t0 = time.time()
        self.model, self.tokenizer = self._load(model_id)
        self.model_id = model_id
        self.context_length = self._detect_context_length()
        try:
            layers = self._make_prompt_cache(self.model)  # one cache per layer
            self.n_layers = len(layers)
            self._batchable = BATCHING and can_batch(layers)
        except Exception:
            self.n_layers, self._batchable = None, False
        self.dialect = detect_dialect(getattr(self.tokenizer, "chat_template", None), self.model_id)
        self.stop_token_ids = frozenset(getattr(self.tokenizer, "eos_token_ids", None) or ())
        self._slots = {}
        self._slot_order = []
        log.info(
            "model loaded in %.1fs (dialect: %s, %s)",
            time.time() - t0,
            self.dialect.name,
            "batching" if self._batchable else "one request at a time",
        )

    def _detect_context_length(self) -> int | None:
        """Native context window (max_position_embeddings). Checked across the
        model and its sub-modules — MoE/multimodal models nest their args
        (e.g. A3B exposes it on model.language_model.args)."""
        candidates = [
            self.model,
            getattr(self.model, "language_model", None),
            getattr(self.model, "model", None),
        ]
        for obj in candidates:
            if obj is None:
                continue
            args = getattr(obj, "args", None) or getattr(obj, "config", None) or obj
            for attr in ("max_position_embeddings", "max_context_length", "context_length"):
                val = getattr(args, attr, None)
                if isinstance(val, int) and val > 0:
                    return val
            text = getattr(args, "text_config", None)
            val = getattr(text, "max_position_embeddings", None) if text else None
            if isinstance(val, int) and val > 0:
                return val
        return None

    @staticmethod
    def _cache_offset(cache) -> int | None:
        """Positions the KV cache holds. Hybrid models mix in layers with no
        position count (linear attention), so take the first layer that has one."""
        for layer in cache:
            offset = getattr(layer, "offset", None)
            if isinstance(offset, int):
                return offset
        return None

    @staticmethod
    def _reset_slot(slot: dict[str, Any]) -> None:
        """Forget a slot's cache, so the next turn prefills cleanly."""
        slot.update(cache=None, tokens=[], saved_offset=0, quantized=False)

    @staticmethod
    def _new_slot() -> dict[str, Any]:
        # append_only: has this thread only ever grown by append (no trim)?
        #   Continuation threads stay True and get KV quantized for free.
        # quantized: do the cache's full-attention layers hold quantized KV?
        #   (a quantized cache can't be trimmed — see reuse_cache).
        return {
            "cache": None,
            "tokens": [],
            "append_only": True,
            "quantized": False,
            "saved_offset": 0,
        }  # positions already persisted to disk (KV-resume)

    def _slot(self, key: str) -> dict[str, Any]:
        """Worker-thread only: the named thread's slot, creating/evicting LRU."""
        slot = self._slots.get(key)
        if slot is None:
            slot = self._new_slot()
            self._slots[key] = slot
        else:
            self._slot_order.remove(key)
        self._slot_order.append(key)  # most-recently-used last
        return slot

    def _trim_slots(self) -> None:
        """Worker-thread only: drop the caches of the conversations idle the longest.
        The first few are always kept; past that, as many as fit the memory budget."""

        def size(slot: dict[str, Any]) -> int:
            return sum(getattr(layer, "nbytes", 0) for layer in slot["cache"] or ())

        idle = [k for k in self._slot_order if not self._slots[k].get("busy")]
        total = sum(size(self._slots[k]) for k in idle)
        for key in idle:
            if len(self._slot_order) <= MIN_CACHE_SLOTS:
                return
            if total <= self._cache_budget and len(self._slot_order) <= MAX_CACHE_SLOTS:
                return
            total -= size(self._slots.pop(key))
            self._slot_order.remove(key)
            log.info("evicted cache slot %r (LRU)", key)

    def swap(self, model_id: str) -> None:
        """Swap the served model; blocks until loaded (or raises on failure)."""

        def produce() -> Iterator[str]:
            import mlx.core as mx

            old_model = self.model
            self.model = None
            del old_model
            mx.clear_cache()
            self._load_model(model_id)
            yield "ok"

        list(self._submit(produce))

    def request_cancel(self, thread: str | None = None) -> bool:
        """Stop a conversation's turn (and its subagents'), or everything when no thread
        is named: it leaves the batch between two passes, mid-prompt too. Callable from
        any thread; returns whether there was anything to stop."""
        hit = self._batch.cancel(thread)
        c = self._active_cancel  # the unbatched path and swaps run one job at a time
        if c is not None:
            c.set()
            return True
        return hit

    def _submit(self, produce: Callable[[], Iterator[Any]], alone: bool = True) -> Iterator[Any]:
        """Run produce() on the worker. `alone`: only once the batch has drained."""
        out_q: queue.Queue = queue.Queue()
        cancel = threading.Event()
        return self._consume((out_q, cancel, produce, alone), out_q, cancel)

    def _consume(self, job: Any, out_q: queue.Queue, cancel: threading.Event) -> Iterator[Any]:
        self._jobs.put(job)  # on first next(): nobody listening, nothing queued
        try:
            while True:
                try:
                    kind, payload = out_q.get(timeout=PING_SECONDS)
                except queue.Empty:
                    # worker still busy (e.g. long prefill) — heartbeat so the
                    # stream keeps flowing and read timeouts don't fire.
                    self.ping_count += 1
                    self.last_ping_ts = time.monotonic()
                    yield GenChunk(text="", ping=True)
                    continue
                if kind == "item":
                    yield payload
                elif kind == "error":
                    raise payload
                else:
                    return
        finally:
            cancel.set()  # client disconnected or finished: stop generating

    # --- public API ---------------------------------------------------------

    def tokenize(
        self,
        chat_messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        enable_thinking: bool = False,
    ) -> list[int]:
        render = getattr(self.dialect, "render_kwargs", lambda _thinking: {})(enable_thinking)
        return self.tokenizer.apply_chat_template(
            chat_messages,
            tools=tools,
            tokenize=True,
            add_generation_prompt=True,
            enable_thinking=enable_thinking,
            **{**getattr(self.dialect, "template_kwargs", {}), **render},
        )

    def ping_status(self) -> dict[str, Any]:
        """Ping count and seconds since the last keep-alive ping (or None)."""
        age = round(time.monotonic() - self.last_ping_ts, 1) if self.last_ping_ts else None
        return {"pings": self.ping_count, "last_ping_age": age}

    def system_stats(self) -> dict[str, Any]:
        """Model + GPU stats for the /stats panel. Memory queries are cheap and
        read-only, so they're safe to call off the worker thread."""
        out: dict[str, Any] = {
            "layers": getattr(self, "n_layers", None),
            "context_length": getattr(self, "context_length", None),
        }
        try:
            mx = self._mx
            out["gpu_active_gb"] = round(mx.get_active_memory() / 1e9, 2)
            out["gpu_peak_gb"] = round(mx.get_peak_memory() / 1e9, 2)
        except Exception:
            pass
        return out

    def cache_snapshot(self, cache_key: str = "main") -> list[int]:
        """Tokens currently held by the named thread's KV cache."""
        slot = self._slots.get(cache_key)
        return list(slot["tokens"]) if slot else []

    def encode(self, text: str) -> list[int]:
        return self.tokenizer.encode(text, add_special_tokens=False)

    def _token_viz(self, resp) -> dict | None:
        """Per-token logprob summary for /viz, from mlx_lm's GenerationResponse.
        Best-effort: any shape mismatch / missing logprobs -> None (no viz, normal
        generation continues)."""
        try:
            mx = self._mx
            lp = getattr(resp, "logprobs", None)
            if lp is None or lp.ndim != 1:  # need the full per-vocab logprob vector
                return None
            p = mx.exp(lp)
            conf = float(p[resp.token])
            entropy = float(-mx.sum(p * lp))  # nats
            k = 5
            idx = mx.argsort(-lp)[:k]  # top-k token ids by probability
            top = [[self.tokenizer.decode([int(i)]), float(p[int(i)])] for i in idx.tolist()]
            return {"conf": conf, "entropy": entropy, "top": top}
        except Exception:
            return None

    def _reuse_cache(self, slot: dict[str, Any], full: list[int], plan_only: bool = False) -> int:
        """Trim/reset this thread's KV cache to the longest shared prefix.

        Agent transcripts are append-only, so consecutive requests on the
        same thread share a long prefix — reusing it skips most prefill.
        With plan_only, just say how much would be reused.
        """
        common = 0
        if slot["cache"] is not None:
            tokens = slot["tokens"]
            common = longest_common_prefix(tokens, full)
            excess = len(tokens) - common
            if plan_only:
                keep = excess == 0 or (common > 0 and self._can_trim(slot["cache"]))
                return common if keep else 0
            if excess > 0:
                trimmed = (
                    common > 0
                    and self._can_trim(slot["cache"])
                    and self._trim(slot["cache"], excess) == excess
                )
                if trimmed:
                    # A live trim succeeded, so this thread genuinely uses
                    # the trimmable-cache path; stop quantizing it (a
                    # quantized cache can't be trimmed). Threads that only
                    # ever append (the continuation case) never reach here,
                    # so they keep quantizing exactly as before.
                    slot["append_only"] = False
                    slot["tokens"] = tokens[:common]
                else:
                    # Rotated sliding window, or quantized (untrimmable)
                    # layers — must reset and re-prefill. Log when it's the
                    # quantization cliff so it's measurable, not silent.
                    if slot["quantized"]:
                        log.info(
                            "cache reset: %d-token trim needed but cache is "
                            "quantized (untrimmable) — full re-prefill",
                            excess,
                        )
                    slot["cache"] = None
        if plan_only:
            return 0
        if slot["cache"] is None:
            # Fresh cache: append-only again until a trim proves otherwise,
            # so post-reset threads resume quantizing like the original did.
            common = 0
            slot["cache"] = self._make_prompt_cache(self.model)
            slot["tokens"] = []
            slot["quantized"] = False
            slot["append_only"] = True
            slot["saved_offset"] = 0
            slot["persist_reset"] = True  # on-disk deltas are now stale
        return common

    def generate(
        self,
        prompt_tokens: list[int],
        max_tokens: int,
        temperature: float | None,
        top_p: float | None,
        stop_sequences: list[str],
        cache_key: str = "main",
        persist_dir: str | None = None,
        viz: bool = False,
    ) -> Iterator[GenChunk]:
        def produce() -> Iterator[GenChunk]:
            sampler = self._make_sampler(
                temp=temperature if temperature is not None else 0.7,
                top_p=top_p if top_p is not None else 0.95,
            )
            full = list(prompt_tokens)
            slot = self._slot(cache_key)
            cached = self._reuse_cache(slot, full)
            stops = StopFilter(stop_sequences)
            last = None
            gen_ids: list[int] = []
            finish = "stop"
            usable = False  # is the cache still a faithful record of what was fed?
            t_start = time.time()

            def on_prefill(processed: int, total: int) -> None:
                # The only place a long prefill can be interrupted — mlx_lm calls
                # this during prefill chunking; raising aborts it.
                if self._active_cancel is not None and self._active_cancel.is_set():
                    raise _Cancelled()
                self.stats = {
                    "active": True,
                    "phase": "prefill",
                    "processed": int(processed),
                    "total": int(total),
                    "cached": cached,
                    "elapsed": round(time.time() - t_start, 1),
                }

            try:
                # Quantize ONLY the full-attention KVCache layers (the ones
                # whose reads grow with context). Do NOT pass kv_bits to
                # mlx_lm — its blanket path also tries to quantize Gemma-4's
                # RotatingKVCache layers, which raises "Quantization NYI".
                # Quantize ONLY append-only (continuation) threads: a quantized
                # KV cache can't be trimmed, so quantizing a thread that later
                # re-renders would force a full-context re-prefill on its next
                # trim. Append-only threads never trim, so this is free.
                if KV_BITS and slot["append_only"]:
                    converted = 0
                    for i, c in enumerate(slot["cache"]):
                        if isinstance(c, self._KVCache) and c.offset > QUANTIZED_KV_START:
                            slot["cache"][i] = c.to_quantized(
                                group_size=KV_GROUP_SIZE, bits=KV_BITS
                            )
                            converted += 1
                    if converted:
                        slot["quantized"] = True
                        log.info(
                            "quantized %d full-attention KV caches to %d-bit", converted, KV_BITS
                        )
                for resp in self._stream_generate(
                    self.model,
                    self.tokenizer,
                    full[cached:],
                    max_tokens=max_tokens,
                    sampler=sampler,
                    prompt_cache=slot["cache"],
                    prompt_progress_callback=on_prefill,
                    prefill_step_size=PREFILL_STEP,
                ):
                    self.stats = {
                        "active": True,
                        "phase": "generate",
                        "generated": resp.generation_tokens,
                        "tps": round(resp.generation_tps, 1),
                        "cached": cached,
                        "elapsed": round(time.time() - t_start, 1),
                    }
                    last = resp
                    gen_ids.append(resp.token)
                    text = stops.feed(resp.text)
                    tok_viz = self._token_viz(resp) if viz else None
                    if text or tok_viz:
                        yield GenChunk(text=text, viz=tok_viz)
                    # Manual stop-sequence handling (mlx_lm only stops on EOS).
                    if stops.hit is not None:
                        finish = "stop_sequence"
                        break
                else:
                    if tail := stops.flush():
                        yield GenChunk(text=tail)
                    finish = (last.finish_reason if last else None) or "stop"
                usable = True
            except GeneratorExit:
                usable = True  # consumer left between tokens: nothing half-written
                raise
            except _Cancelled:
                finish = "cancelled"
            finally:
                # Ask the cache how far it got instead of assuming. Anything that
                # stopped mid-forward (a cancelled prefill, a Metal error) leaves
                # layers out of step with each other, so that cache is dropped.
                held = (
                    cached_tokens(full + gen_ids, self._cache_offset(slot["cache"]))
                    if usable
                    else None
                )
                if held is None:
                    self._reset_slot(slot)
                else:
                    slot["tokens"] = held
                self._trim_slots()
                self.stats = {"active": False}
            if persist_dir and slot["cache"] is not None:
                # Append this turn's KV delta to disk (worker thread → mlx-safe).
                self._persist_kv_delta(cache_key, slot, persist_dir)
            yield GenChunk(
                text="",
                done=True,
                prompt_tokens=len(full),
                cached_tokens=cached,
                generation_tokens=last.generation_tokens if last else 0,
                prompt_tps=last.prompt_tps if last else 0.0,
                generation_tps=last.generation_tps if last else 0.0,
                peak_memory=last.peak_memory if last else 0.0,
                finish_reason=finish,
            )

        if not self._batchable:
            return self._submit(produce)
        req = Request(
            prompt=list(prompt_tokens),
            max_tokens=max_tokens,
            sampler=self._make_sampler(
                temp=temperature if temperature is not None else 0.7,
                top_p=top_p if top_p is not None else 0.95,
            ),
            stops=StopFilter(stop_sequences),
            cache_key=cache_key,
            persist_dir=persist_dir,
            viz=viz,
        )
        return self._consume(req, req.out_q, req.cancel)

    # --- KV-cache persistence (warm --resume) --------------------------------
    # Incremental: each turn appends only the new positions' KV to a numbered
    # delta file under <session>/kvcache/<thread>/, so writes are small. Restored
    # by replaying the deltas in order. Plain KVCache layers only — quantized /
    # rotating caches are skipped (resume falls back to a cold prefill), a known
    # follow-up. Everything here is best-effort: any failure → no persistence,
    # never a broken turn.

    def _persist_kv_delta(self, thread: str, slot: dict, persist_dir: str) -> None:
        try:
            from ..core import kvpersist

            cache = slot.get("cache")
            if cache is None:
                return
            if not all(isinstance(c, self._KVCache) for c in cache):
                return  # quantized/rotating layers: delta-slice not supported yet
            d = kvpersist.thread_dir(persist_dir, thread)
            start = slot.get("saved_offset", 0)
            if slot.pop("persist_reset", False):
                kvpersist.clear(d)  # stale deltas after a reset
                start = 0
            end = int(cache[0].offset)
            d.mkdir(parents=True, exist_ok=True)
            if end > start:
                arrays = {}
                for i, c in enumerate(cache):
                    k, v = c.state
                    arrays[f"{i}.k"] = k[:, :, start:end, :]
                    arrays[f"{i}.v"] = v[:, :, start:end, :]
                seq = kvpersist.next_seq(d)
                self._mx.save_safetensors(
                    str(kvpersist.delta_path(d, seq)),
                    arrays,
                    metadata={"start": str(start), "end": str(end)},
                )
                slot["saved_offset"] = end
            kvpersist.write_json(kvpersist.tokens_path(d), slot["tokens"])
            kvpersist.write_json(kvpersist.model_path(d), {"model": self.model_id})
        except Exception as exc:  # never let persistence break generation
            log.info("kv persist skipped (%s): %s", thread, exc)

    def rehydrate(self, thread: str, persist_dir: str) -> str:
        """Replay on-disk KV deltas into the thread's slot (if cold). Returns a
        short status string. Best-effort: on any mismatch the slot is left cold
        and the next turn prefills normally."""

        def produce() -> Iterator[str]:
            from ..core import kvpersist

            slot = self._slot(thread)
            if slot.get("busy") or (slot.get("cache") is not None and slot.get("tokens")):
                yield "warm"  # already in memory; nothing to load
                return
            try:
                d = kvpersist.thread_dir(persist_dir, thread)
                files = kvpersist.delta_files(d)
                tokens = kvpersist.read_json(kvpersist.tokens_path(d))
                if not files or not tokens:
                    yield "cold"
                    return
                # A KV cache only means something to the model that wrote it.
                saved = (kvpersist.read_json(kvpersist.model_path(d)) or {}).get("model")
                if saved != self.model_id:
                    yield f"cold (saved by {saved or 'an older kas'})"
                    return
                cache = self._make_prompt_cache(self.model)
                if not all(isinstance(c, self._KVCache) for c in cache):
                    yield "cold (non-plain cache)"
                    return
                ks: list = [[] for _ in cache]
                vs: list = [[] for _ in cache]
                for f in files:
                    arr = self._mx.load(str(f))
                    for i in range(len(cache)):
                        ks[i].append(arr[f"{i}.k"])
                        vs[i].append(arr[f"{i}.v"])
                for i, c in enumerate(cache):
                    c.state = (
                        self._mx.concatenate(ks[i], axis=2),
                        self._mx.concatenate(vs[i], axis=2),
                    )
                if int(cache[0].offset) != len(tokens):
                    yield "cold (token record and KV disagree)"
                    return
                slot["cache"] = cache
                slot["tokens"] = list(tokens)
                slot["saved_offset"] = int(cache[0].offset)
                slot["append_only"] = True
                slot["quantized"] = False
                log.info("kv rehydrate: restored %d tokens for %r", cache[0].offset, thread)
                yield f"rehydrated {cache[0].offset}"
            except Exception as exc:
                log.info("kv rehydrate failed (cold) for %r: %s", thread, exc)
                self._reset_slot(slot)
                yield "cold"

        said = [x for x in self._submit(produce, alone=False) if isinstance(x, str)]
        return (said or ["cold"])[-1]
