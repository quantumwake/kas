"""Continuous batching in the MLX engine, on a tiny random model (Apple Silicon only).

Run:  uv run python tests/test_batching.py
"""

import importlib.util
import pathlib
import sys
import threading
import time

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

if sys.platform != "darwin" or importlib.util.find_spec("mlx_lm") is None:
    print("SKIP: needs mlx-lm on Apple Silicon")
    sys.exit(0)

import mlx.core as mx  # noqa: E402
import mlx_lm  # noqa: E402
from mlx_lm.models import llama, muse_glimmer  # noqa: E402
from mlx_lm.tokenizer_utils import TokenizerWrapper  # noqa: E402

EOS = 1


class Detokenizer:
    """Each token is one letter-ish chunk, so text and tokens line up."""

    def __init__(self):
        self.new = ""

    def add_token(self, t):
        self.new += f"<{t}>"

    def finalize(self):
        pass

    @property
    def last_segment(self):
        out, self.new = self.new, ""
        return out


class Tokenizer(TokenizerWrapper):  # so the unbatched path takes it as it is
    chat_template = None
    eos_token_ids = {EOS}

    def __init__(self):
        pass

    @property
    def detokenizer(self):
        return Detokenizer()

    def decode(self, ids):
        return "".join(f"<{t}>" for t in ids)


def tiny(kind):
    mx.random.seed(7)
    small = dict(vocab_size=97, hidden_size=32, num_hidden_layers=4, intermediate_size=64)
    if kind == "sliding":  # rotating and plain caches side by side, as in Glimmer
        args = muse_glimmer.ModelArgs(
            **small, num_attention_heads=4, num_key_value_heads=2, head_dim=8, sliding_window=24
        )
        model = muse_glimmer.Model(args)
    else:
        args = llama.ModelArgs(
            model_type="llama", **small, num_attention_heads=4, rms_norm_eps=1e-5
        )
        model = llama.Model(args)
    mx.eval(model.parameters())
    return model


KIND = "plain"
mlx_lm.load = lambda model_id: (tiny(KIND), Tokenizer())

from server.backends import mlx as backend  # noqa: E402
from server.backends import mlx_batch as backend_batch  # noqa: E402

GREEDY = dict(temperature=0, top_p=1.0, stop_sequences=[])


def turn(eng, prompt, key, n=20, **kw):
    chunks = list(eng.generate(prompt, n, **{**GREEDY, **kw}, cache_key=key))
    chunks = [c for c in chunks if not c.ping]
    return "".join(c.text for c in chunks), chunks[-1]


def together(eng, jobs):
    out = {}
    ts = [
        threading.Thread(target=lambda j=j: out.__setitem__(j["key"], turn(eng, **j))) for j in jobs
    ]
    [t.start() for t in ts]
    [t.join(60) for t in ts]
    assert len(out) == len(jobs), "a turn never came back"
    return out


def until(true, seconds=30):
    t0 = time.time()
    while not true():
        assert time.time() - t0 < seconds, "timed out"
        time.sleep(0.005)


def prompt(seed, n):
    return [2 + (seed * 31 + i * i * 7) % 90 for i in range(n)]


for KIND in ("plain", "sliding"):
    backend.BATCHING = False  # KAS_BATCH=0: the path for models that can't be batched
    old = backend.MlxEngine(f"tiny/{KIND}")
    backend.BATCHING = True
    eng = backend.MlxEngine(f"tiny/{KIND}")
    assert eng._batchable and not old._batchable
    lengths = [5, 9, 40, 200, 33, 700]
    jobs = [dict(prompt=prompt(i, n), key=f"u{i}") for i, n in enumerate(lengths)]
    alone = {}
    for j in jobs:
        alone[j["key"]] = turn(eng, j["prompt"], "solo-" + j["key"])
        assert turn(old, **j)[0] == alone[j["key"]][0], f"{KIND}: the two paths disagree"
    got = together(eng, jobs)
    for k in alone:
        assert got[k][0] == alone[k][0], f"{KIND} {k}: batched differs from alone"
        assert got[k][1].cached_tokens == 0
    print(f"{KIND}: same tokens batched as alone: OK")

    # the next turn reads only what is new, and says the same as a cold run would
    again = [dict(prompt=eng.cache_snapshot(j["key"]) + prompt(9, 6), key=j["key"]) for j in jobs]
    cold = {j["key"]: turn(eng, j["prompt"], "cold-" + j["key"]) for j in again}
    warm = together(eng, again)
    for j in again:
        k = j["key"]
        assert warm[k][1].cached_tokens == len(j["prompt"]) - 6, (k, warm[k][1])
        assert warm[k][0] == cold[k][0], f"{KIND} {k}: warm turn differs from cold"
    print(f"{KIND}: next turn starts from its own cache: OK")
    eng.close(), old.close()

KIND = "plain"
eng = backend.MlxEngine("tiny/rest")

# clients that name no conversation and start with the same words look like one: they
# must not queue for its cache, unless the prompt is long enough for that to pay
same = [dict(prompt=prompt(3, 30), key="x") for _ in range(2)]
results = []
ts = [threading.Thread(target=lambda j=j: results.append(turn(eng, **j))) for j in same]
[t.start() for t in ts]
[t.join(60) for t in ts]
assert len(results) == 2 and results[0][0] == results[1][0]
most = []
gens = [eng.generate(prompt(3, 30), 400, **GREEDY, cache_key="y") for _ in range(4)]
ts = [threading.Thread(target=list, args=(g,)) for g in gens]
[t.start() for t in ts]
while any(t.is_alive() for t in ts):
    most.append(len(eng._batch._running))
    time.sleep(0.001)
assert max(most) == 4, max(most)
backend_batch.FRESH_PROMPT, most = 20, []
ts = [threading.Thread(target=lambda j=j: results.append(turn(eng, **j))) for j in same]
[t.start() for t in ts]
while any(t.is_alive() for t in ts):
    most.append(len(eng._batch._running))
    time.sleep(0.001)
assert max(most) == 1 and results[2][0] == results[3][0] == results[0][0]
backend_batch.FRESH_PROMPT = 2048
print("one conversation, several turns at once: OK")

# a stop string ends only its own turn, and is not shown
text, _ = turn(eng, prompt(1, 12), "s", n=12)
stop = "".join(text.partition(">")[2].partition(">")[:2])  # the second token
out = together(
    eng,
    [
        dict(prompt=prompt(1, 12), key="s1", n=12, stop_sequences=[stop]),
        dict(prompt=prompt(1, 12), key="s2", n=12),
    ],
)
assert out["s1"][0] == text[: text.index(stop)] and out["s1"][1].finish_reason == "stop_sequence"
assert out["s2"][0] == text
print("stop string: OK")

# cancelling a conversation takes its subagents along and leaves everyone else
ends = {}


def long_turn(key):
    ends[key] = turn(eng, prompt(5, 20), key, n=100_000)[1].finish_reason


ts = [
    threading.Thread(target=long_turn, args=(k,), daemon=True) for k in ("a", "a-sub-1", "ab", "b")
]
[t.start() for t in ts]
names = ("a", "a-sub-1", "ab", "b")
until(lambda: all((eng._batch.stats_for(k) or {}).get("generated", 0) > 3 for k in names))
assert eng.request_cancel("a")
[t.join(20) for t in ts[:2]]
assert ends == {"a": "cancelled", "a-sub-1": "cancelled"}, ends
until(lambda: eng.stats.get("requests") == 2)
assert eng.stats_for("b")["phase"] == "generate"
assert eng.request_cancel()  # no name: everything
[t.join(20) for t in ts]
assert ends["b"] == ends["ab"] == "cancelled" and not eng.request_cancel()
held = eng.cache_snapshot("a")  # what it had is still good for the next turn
assert len(held) > 20 and turn(eng, held + [7, 8], "a")[1].cached_tokens == len(held)
print("cancel one, cancel all: OK")

# while a long prompt is read, a reply under way keeps coming
seen = []
reader = threading.Thread(target=lambda: turn(eng, prompt(8, 6000), "reader", n=1))
for _c in eng.generate(prompt(3, 10), 100_000, **GREEDY, cache_key="reply"):
    if len(seen) == 5:
        reader.start()
    seen.append(eng._batch.stats_for("reader"))
    if len(seen) > 6 and (seen[-1] or {}).get("phase") != "prefill" and any(seen):
        break
reader.join(30)
progress = [s["processed"] for s in seen if s and s["phase"] == "prefill"]
assert len(progress) >= 6000 / backend_batch.PREFILL_BUSY, len(progress)
until(lambda: not eng._batch.busy)
print("replies keep coming while a prompt is read: OK")

# a client that goes away frees its place
gen = eng.generate(prompt(2, 10), 100_000, **GREEDY, cache_key="gone")
next(gen)
gen.close()
until(lambda: not eng._batch.busy)
print("client gone: OK")

# a failed pass fails the turns in it, and the next one works
real, calls = eng._batch._gen.next, []


def broken():
    calls.append(1)
    raise RuntimeError("GPU says no")


eng._batch._gen.next = broken
try:
    turn(eng, prompt(4, 10), "f")
except RuntimeError as exc:
    assert "GPU says no" in str(exc)
else:
    raise AssertionError("the failure was swallowed")
assert eng.cache_snapshot("f") == [] and turn(eng, prompt(4, 10), "f")[0]
print("failed pass: OK")

# a swap waits for the turns that are running, then the new model serves
t = threading.Thread(target=lambda: ends.__setitem__("w", turn(eng, prompt(6, 10), "w", n=60)))
t.start()
while not eng._batch.busy and t.is_alive():
    time.sleep(0.001)
eng.swap("tiny/other")
t.join(20)
assert ends["w"][1].finish_reason in ("length", "stop") and eng.model_id == "tiny/other"
assert turn(eng, prompt(6, 10), "w")[1].cached_tokens == 0  # the old model's cache is gone
print("swap: OK")

# caches are kept within the budget, oldest out first
backend.MIN_CACHE_SLOTS, eng._cache_budget = 1, 0
turn(eng, prompt(1, 30), "old"), turn(eng, prompt(2, 30), "new")
assert eng.cache_snapshot("old") == [] and eng.cache_snapshot("new")
print("cache budget: OK")
eng.close()
print("all batching tests passed")
