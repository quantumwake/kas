<p align="center">
  <img src="docs/screenshot-agent.svg" alt="kas runs a failing test, fixes the bug and runs it again, using a local model" width="760" />
</p>

<p align="center">
  <a href="https://github.com/quantumwake/kas/actions/workflows/ci.yml"><img src="https://github.com/quantumwake/kas/actions/workflows/ci.yml/badge.svg?branch=main" alt="CI" /></a>
  <a href="https://github.com/quantumwake/kas/actions/workflows/llama-cpp.yml"><img src="https://github.com/quantumwake/kas/actions/workflows/llama-cpp.yml/badge.svg?branch=main" alt="GGUF backend" /></a>
</p>

**K.A.S — Kasra's Agentic Shell.** Run open models **locally** — on Apple Silicon
(MLX) or NVIDIA (llama.cpp/GGUF) — behind an **Anthropic Messages-compatible
server**, driven by an agentic TUI. Offline, no telemetry: tool use, streaming,
thinking, subagents, KV-cache continuation, and local recall, all on your iron.

## Install

```sh
curl -fsSL https://raw.githubusercontent.com/quantumwake/kas/main/install.sh | sh
```

Installs `kas` + `kas-server` as a [uv](https://docs.astral.sh/uv/) tool. It's
**GPU-aware**: MLX on Apple Silicon, a CUDA llama.cpp build on NVIDIA (prebuilt
wheel, ~10 s). Optional features (voice, vision, image-gen, web) install via
`kas doctor --install`. Uninstall: `…/main/uninstall.sh | sh`.

## Quick start

```sh
# 1. start the server — the FIRST run downloads the model (progress is shown)
kas serve --model mlx-community/Qwen3.6-27B-4bit          # Apple Silicon (MLX)
#   …or on NVIDIA:   kas serve --model unsloth/Qwen3.6-27B-MTP-GGUF

kas                # 2. launch the agent TUI

kas --yolo "build me an asteroids game in ./game, then run it"   # one-shot
```

A 27B 4-bit model is ~15 GB on first download. Once you have models, bare
`kas serve` loads the default and `kas` offers to start one and pick from what's
downloaded. Manage the daemon with `kas serve --status | --stop | --logs`. The
agent alone is portable — point it anywhere with `kas --base-url http://host:port`.

## NVIDIA / GGUF

Same agent, GGUF models through llama.cpp. Point `--model` at any Hugging Face
GGUF repo:

```sh
kas serve --model unsloth/Qwen3.6-27B-MTP-GGUF             # quant auto-picked
kas serve --model unsloth/gemma-4-31B-it-qat-GGUF --quant Q4_K_M
```

kas handles the GGUF rough edges for you: quant selection (`--quant` to pin),
context **auto-sized to the model + GPU** (a hybrid 27B fits 128 k on a 40 GB
card; a dense 31B backs off to fit), Flash Attention on, and live GPU memory in
`/stats`. Details in [`docs/backends.md`](docs/backends.md).

## Models

- 🍎 **MLX** — default `mlx-community/Qwen3.6-27B-4bit`; switch live with `/model`.
- 🦙 **Muse Glimmer 1.5** (Meta, 30B) — `kas serve --model
  mlx-community/Muse-Glimmer-1.5-30B-MLX-4bit`, ~20 GB, or our
  [8-bit](https://huggingface.co/krasaee/Muse-Glimmer-1.5-30B-MLX-8bit), closer to the
  original but ~30 GB. Text only for now. It always
  reasons first; `KAS_REASONING_EFFORT=low|medium|high|xhigh` sets how much (default
  medium). Build your own quant from Meta's weights with `scripts/convert_glimmer.py`.
- 🟩 **GGUF** — any HF GGUF repo via `--model` (NVIDIA/CPU).

Tool calls are parsed per family (qwen · llama · mistral · harmony · hermes ·
deepseek · kimi · gemma · muse), auto-detected from the chat template.

## Flags & config

```text
kas [task]                 interactive TUI, or one-shot if a task is given
  --agent NAME             use one of your agents
  --yolo                   run bash without per-command confirmation
  --model ID --quant Q     pick a model (GGUF quant optional)
  --base-url URL           talk to a remote server (default 127.0.0.1:8765)
  --net / --art            enable web tools / image generation (opt-in)
  --resume [ID]            continue a saved session (warm KV)
kas serve --stop|--status|--logs|--no-daemon
```

Env vars mirror the flags (`KAS_MODEL`, `KAS_BASE_URL`, `KAS_MAX_TOKENS`, …).
GGUF tuning: `KAS_GGUF_QUANT`, `KAS_CTX` / `KAS_CTX_MAX`, `KAS_GPU_LAYERS`,
`KAS_FLASH_ATTN`, `KAS_BACKEND`. Run `kas doctor` for a capability report.

## Your own agents

An agent is a folder: what it's for, which model it wants, and the skills it needs.

```text
~/.kas/agents/reviewer/          or .kas/agents/reviewer/ inside a project
  AGENT.md                       its purpose, in plain words
  skills/review-python/SKILL.md  skills only this agent has (optional)
```

```sh
kas agents new reviewer          # makes the folder; then edit AGENT.md
kas agents                       # list yours
kas --agent reviewer             # chat with it
kas --agent reviewer "review the last commit"
```

If no server is running, kas offers to start one with the agent's `model`. Example:
[`examples/agents/reviewer`](examples/agents/reviewer).

## Skills

A skill is a folder with a `SKILL.md`: a short description plus instructions. The
model sees the descriptions and loads a skill when one fits, or you run it yourself
with `/<name> [args]`. Same format as Claude Code and opencode.

```text
.kas/skills/<name>/SKILL.md      this project   (.claude/skills works too)
~/.kas/skills/<name>/SKILL.md    all your projects
```

`/skills` lists them. After adding one, use `/skills reload`. Example:
[`examples/skills`](examples/skills).

## Hooks

Hooks run your own commands around what the agent does, to block, approve or check
it. Put them in `~/.kas/settings.json`, or in a project's `.kas/settings.json`:

```json
{"hooks": {"PreToolUse": [
  {"matcher": "bash", "hooks": [{"type": "command", "command": "python3 guard.py"}]}
]}}
```

| Event | Runs | Can |
|---|---|---|
| `SessionStart` | with the first message | add context |
| `UserPromptSubmit` | on each message you send | block it, add context |
| `PreToolUse` | before a tool call | block, allow, ask you, change the arguments |
| `PostToolUse` | after a tool call | send feedback to the model |
| `Stop` | when the agent thinks it's done | send it back to work (3 times at most) |
| `SessionEnd` | when you quit | only observe |

The command gets the event as JSON on stdin. Exit 0 continues; exit 2 blocks, and
stderr tells the model why. A hook that crashes or times out gives a warning and
does **not** block. `matcher` is a regex on the tool name (`bash`, `write_file`,
`edit_file`, `apply_patch`, …).

A project's hooks are **off until you approve them** (`/hooks`, then `/hooks trust`,
or `kas hooks trust`), and any edit to the file needs a new approval. Hooks guard
against mistakes; they aren't a sandbox. Example: [`examples/hooks`](examples/hooks).

## Several users at once

On Apple Silicon, one server answers many conversations together: each pass through the
model makes one token for every active reply. Every conversation keeps its own cache, so a
follow-up only reads what's new. Muse Glimmer 1.5 4-bit on an M3 Max, everybody starting at
the same moment with a page of code:

| Users | Follow-up starts after | Speed of each reply |
|---|---|---|
| 1 | 0.5 s | 15 tok/s |
| 4 | 1.5 s | 6 tok/s |
| 16 | 3.4 s | 5 tok/s |

The first reply takes longer, because long prompts are read one after the other: typically
5 s with one user, 44 s with eight.

| Setting | Default | |
|---|---|---|
| `KAS_BATCH_SIZE` | 16 | most replies at once; the rest wait their turn |
| `KAS_CACHE_GB` | 1/8 of the GPU's memory | caches kept for conversations that are idle |
| `KAS_REPLY_SHARE` | 0.5 | higher favours running replies, lower favours new prompts |
| `KAS_BATCH=0` | | one request at a time, with the cache of long chats squeezed to 8 bits |

GGUF and vision models still answer one request at a time.

## Using another harness

The server speaks the Anthropic Messages API, so other agents can use it too. For
[opencode](https://opencode.ai), start `kas serve` and copy
[`examples/opencode/opencode.json`](examples/opencode/opencode.json) into your project.
Keep its `enabled_providers` line: without it, an opencode started outside that folder
quietly uses its own hosted model, and your files leave your machine.

## What makes it tick

- **KV continuation** — agent turns prefill only the new tokens, not the whole
  transcript (≈ constant per-turn cost); persisted, so `--resume` rehydrates warm.
- **Per-thread caches + subagents** — the agent and each subagent get their own
  KV slot; delegate a subtask to a fresh context, only the report returns.
- **Compaction + recall** — compaction triggers on falling decode tok/s; local
  BM25 over code/docs/memory (`--memory`, offline) keeps it lossless.
- **Live + cancellable** — steer mid-task, `Esc` cancels even an in-flight
  prefill, `/model` hot-swaps the served model with no restart.

- **See what it's sure of** — `/viz heatmap` colours each word by the model's
  confidence (green sure, red unsure):

<p align="center">
  <img src="docs/screenshot-heatmap.svg" alt="An answer in kas with each word coloured by the model's confidence" width="680" />
</p>

Architecture (hexagonal ports & adapters): [`docs/backends.md`](docs/backends.md).

## Tested

✅ run end-to-end · 🟡 runs, lightly checked

| GPU | Backend | Models |
|---|---|---|
| 🍎 Apple Silicon | MLX | ✅ Muse-Glimmer-1.5-30B · Qwen3.6-27B · gpt-oss-20b · Gemma 3/4 · Llama-3.2 · Mistral-7B |
| 🟩 NVIDIA A100 40 GB | llama.cpp · CUDA | ✅ Qwen3.6-27B-MTP @ 128 k · gemma-4-31B · 🟡 Qwen-AgentWorld-35B, GLM-5.2 |
| 🖥️ Linux/macOS CPU | llama.cpp | ✅ Qwen2.5-0.5B (CI smoke) |

Ran a combo we don't list (NVIDIA, AMD/ROCm, …)? A one-line PR note is gold. ❤️

## Troubleshooting

<details><summary>NVIDIA GPU idle / running on CPU</summary>

`llama-cpp-python` was built CPU-only. Re-run the **installer** (not bare pip),
then check: `python -c "import llama_cpp,glob,pathlib as p; print(glob.glob(str(p.Path(llama_cpp.__file__).parent/'lib'/'*cuda*')) or 'NO CUDA')"`
</details>

<details><summary>Context feels small / <code>llama_decode returned 1</code></summary>

Fixed — context is auto-sized to the model and GPU (no flat cap), and a full KV
ends the turn cleanly so you can continue. Force it with `KAS_CTX` / `KAS_CTX_MAX`.
</details>

<details><summary><code>Failed to create llama_context</code> on load</summary>

The KV didn't fit VRAM; kas auto-backs-off, or cap it: `KAS_CTX_MAX=32768`. Keep
Flash Attention on for sliding-window models (gemma).
</details>

<details><summary>Garbage output / leaked markers (<code>&lt;|im_end|&gt;</code>, <code>&lt;turn|&gt;</code>)</summary>

GGUF-backend bugs, fixed — upgrade `kas`. A new model leaking a marker is a
dialect gap; open an issue with the model id.
</details>

## Other backends

Point the agent at any Anthropic/OpenAI-compatible server (Ollama, LM Studio,
vLLM, TGI): `kas --base-url http://host:port`. For the full feature set (KV
continuation, per-session caches), add an adapter under `server/backends/`
satisfying the `EngineLike` port in
[`server/core/ports.py`](server/core/ports.py). A native Ollama/LM Studio adapter
is a great first PR.
