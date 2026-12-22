"""kas agent — CLI composition root.

Parses args, applies them to the shared config, wires the concrete adapters
(ConsoleIO / TUI, ToolRunner, SessionStore) to the core loop, and dispatches:
`kas serve ...` (inference daemon), `kas --sessions`, `kas --resume`, a one-shot
task, the TUI, or the plain REPL.
"""

import argparse
import os
import pathlib
import re
import subprocess
import sys
import time

import anthropic
import httpx

from . import config
from .adapters import agents
from .adapters.hooks import HookRunner
from .adapters.skills import SkillStore
from .adapters.storage.filesystem import SessionStore
from .adapters.tools.executor import ToolRunner
from .adapters.ui.console import ConsoleIO
from .config import served_info
from .core.hooks import admit_prompt
from .core.loop import agent_turn

HELP = """\
kas: an AI agent that runs on models on your own machine

  kas                           start a chat (offers to start a model if none is running)
  kas "fix the failing test"    do one task, then exit
  kas --agent NAME              chat with one of your agents
  kas --resume                  go on with the last session in this folder

set up
  kas agents                    your agents; `kas agents new NAME` makes one
  kas skills                    skills the agent can use here
  kas hooks                     your commands that run around the agent's actions
  kas serve --model ID          start a model (then --status, --logs, --stop)
  kas models                    models on this machine
  kas doctor                    what this machine can run, and how to add features

options
  --yolo                        run shell commands without asking
  --net                         allow web search and fetch
  --art                         allow image and video generation
  --model ID                    use this model
  --workdir DIR                 work in another folder
  --base-url URL                use a server on another machine

In a chat, type / to see the commands. Every option: kas help all
"""


def _server_state() -> tuple[pathlib.Path, pathlib.Path, pathlib.Path]:
    """The ~/.kas dir plus the server pid/log paths (created on first use)."""
    state = pathlib.Path.home() / ".kas"
    state.mkdir(exist_ok=True)
    return state, state / "server.pid", state / "server.log"


def _spawn_server(port: int, model: str | None = None) -> subprocess.Popen:
    """Spawn the inference server as a detached process and record its pid.

    A distinct `python -m server.cli` process (not a re-entry of kas) avoids the
    pidfile self-detection footgun.
    """
    _, pidf, logf = _server_state()
    env = {**os.environ}
    if model:
        env["KAS_MODEL"] = model
    log = open(logf, "a")
    proc = subprocess.Popen(
        [sys.executable, "-m", "server.cli", "--port", str(port)],
        stdout=log,
        stderr=log,
        start_new_session=True,
        env=env,
    )
    pidf.write_text(str(proc.pid))
    return proc


def _log_tail(logf) -> str:
    """The latest non-empty progress fragment from the daemon log. HF download
    bars use carriage returns, so split on both CR and LF and take the last
    fragment — that's the live download %/speed or the current load message."""
    try:
        data = pathlib.Path(logf).read_bytes()[-4096:].decode("utf-8", "replace")
    except Exception:
        return ""
    frags = [f.strip() for f in re.split(r"[\r\n]+", data) if f.strip()]
    return frags[-1] if frags else ""


def _size(path: pathlib.Path) -> int:
    return path.stat().st_size if path.exists() else 0


def _failure_reason(logf: pathlib.Path, since: int) -> str:
    """Why the server we just spawned died: the last exception it logged."""
    # a server that died before it wrote a line leaves no log at all (a fresh
    # machine has no ~/.kas/server.log yet): say so instead of crashing here
    try:
        with open(logf, "rb") as f:
            f.seek(since)
            text = f.read().decode("utf-8", "replace")
    except OSError:
        return "it stopped before it wrote a log"
    errors = re.findall(r"^(?:[\w.]+\.)?\w*(?:Error|Exception|Exit): .+$", text, re.M)
    if not errors:
        return "it stopped, or stalled, without saying why"
    if "not supported" in errors[-1] and "Model type" in errors[-1]:
        return f"{errors[-1]}\nThis kas is too old for that model, or the model isn't supported."
    return errors[-1]


def _pids_on_port(port: int) -> list[int]:
    """PIDs LISTENING on the port (via lsof). Lets `--stop` kill a server that
    isn't in our pidfile — a stale pidfile, or one started via bare `kas-server`
    or `make start` — instead of leaving it holding the GPU and blocking the port."""
    try:
        out = subprocess.run(
            ["lsof", "-ti", f"tcp:{port}", "-sTCP:LISTEN"],
            capture_output=True,
            text=True,
            timeout=3,
        ).stdout
        return sorted({int(x) for x in out.split()})
    except Exception:
        return []


def _signal_pid(p: int, sig) -> None:
    """Signal a process — its whole group where the OS supports it (the daemon is
    its own session), so a stray child can't keep the GPU/port."""
    try:
        if hasattr(os, "getpgid"):
            os.killpg(os.getpgid(p), sig)
        else:
            os.kill(p, sig)
    except OSError:
        pass


def _wait_for_server(base: str, proc: subprocess.Popen, logf=None, stall_polls: int = 120) -> bool:
    """Poll base/v1/models until it answers; False if the process dies or stalls.

    Surfaces the daemon log tail while waiting, so a multi-GB model DOWNLOAD/load
    shows live progress instead of a frozen "loading model…" prompt. Gives up only
    after `stall_polls` consecutive polls with NO log change and no response (a hung
    start) — so a slow-but-progressing download waits as long as it needs.

    The liveness check comes BEFORE the probe each iteration: if our child exited
    (e.g. it hit an occupied port and the preflight aborted it), an unrelated
    server still answering on `base` must not be mistaken for ours."""
    last, stall = "", 0
    while True:
        if proc.poll() is not None:  # our child died — don't be fooled by an orphan
            if last:
                print()
            return False
        try:
            httpx.get(base + "/v1/models", timeout=1)
            if last:
                print()  # close out the in-place progress line
            return True
        except Exception:
            line = _log_tail(logf) if logf else ""
            if line and line != last:
                print("\r  " + line[:110].ljust(len(last)), end="", flush=True)
                last, stall = line, 0
            else:
                stall += 1
                if stall >= stall_polls:
                    if last:
                        print()
                    return False
            time.sleep(2)


def _is_local_url(url: str) -> bool:
    return httpx.URL(url).host in ("127.0.0.1", "localhost", "0.0.0.0", "::1")


def _pick_model() -> str | None:
    """Prompt for which model to load: a number from the locally downloaded list,
    a typed Hugging Face model id, or empty for the server's default. Returns the
    chosen id, or None for the default.
    """
    from scripts.select_model import model_info

    models = model_info()
    if models:
        print("available local models:")
        for i, m in enumerate(models, 1):
            tag = m["size_h"] + ("" if m["complete"] else ", partial")
            print(f"  {i}) {m['id']}  [{tag}]")
        prompt = "pick a number, or type a HF model id (Enter = server default): "
    else:
        prompt = "no local models found — type a HF model id (Enter = server default): "
    try:
        raw = input(prompt).strip()
    except EOFError:
        return None
    if not raw:
        return None  # server default
    if raw.isdigit() and models and 1 <= int(raw) <= len(models):
        return models[int(raw) - 1]["id"]
    return raw  # an HF model id typed verbatim (downloaded on first load if needed)


def _offer_to_start_server(base_url: str, model: str | None) -> tuple[str | None, int | None]:
    """The server is unreachable. If base_url is local and we're on a TTY, offer
    to start one and wait for it to load. Returns (served_model, context_limit)
    on success, else (None, None) — the caller then exits with the usual hint.
    """
    if not _is_local_url(base_url) or not sys.stdin.isatty():
        return None, None  # remote server, or non-interactive — not ours to start
    try:
        ans = input(f"No kas server running at {base_url}. Start one now? [Y/n] ").strip().lower()
    except EOFError:
        return None, None
    if ans not in ("", "y", "yes"):
        return None, None
    if model is None:  # no --model given: let the user pick or type one
        model = _pick_model()
    port = httpx.URL(base_url).port or 8765
    print(
        f"starting kas server{f' with {model}' if model else ''} — the first load "
        "pulls the model into the GPU and can take a while…"
    )
    logf = _server_state()[2]
    before = _size(logf)
    proc = _spawn_server(port, model=model)
    # the log gives live download progress, and stall detection needs it
    if _wait_for_server(base_url, proc, logf=logf):
        print("server ready.")
        return served_info(base_url)
    print(f"the server didn't start: {_failure_reason(logf, before)}\nfull log: {logf}")
    return None, None


def serve_main(argv: list[str]) -> None:
    """`kas serve` — run the inference server. Daemonizes by default."""
    import signal

    from scripts.version import kas_version

    ap = argparse.ArgumentParser(prog="kas serve")
    ap.add_argument("--version", action="version", version=f"kas {kas_version()}")
    ap.add_argument("--port", type=int, default=int(os.environ.get("KAS_PORT", "8765")))
    ap.add_argument("--model", default=None, help="model repo to load")
    ap.add_argument(
        "--quant", default=None, help="GGUF quant to load (e.g. Q4_K_M); else auto-picked"
    )
    ap.add_argument(
        "--daemon",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="run in background (default; --no-daemon to run in foreground)",
    )
    ap.add_argument("--stop", action="store_true", help="stop the running server")
    ap.add_argument("--status", action="store_true", help="show server status")
    ap.add_argument("--logs", action="store_true", help="tail the server log")
    a = ap.parse_args(argv)

    _, pidf, logf = _server_state()
    base = f"http://127.0.0.1:{a.port}"

    def pid() -> int | None:
        try:
            p = int(pidf.read_text())
            os.kill(p, 0)
            return p
        except (OSError, ValueError):
            return None

    if a.stop:
        # Kill BOTH the pidfile-tracked process AND anything still LISTENING on the
        # port — a server started via bare `kas-server` / `make start`, or left by a
        # stale pidfile, would otherwise keep holding the GPU (the old `--stop` only
        # knew the pidfile, so it reported "not running" while a model stayed loaded).
        targets = [p for p in (pid(),) if p]
        targets += [op for op in _pids_on_port(a.port) if op not in targets]
        pidf.unlink(missing_ok=True)
        if not targets:
            print("not running")
            return
        for t in targets:  # graceful first
            _signal_pid(t, signal.SIGTERM)
        for _ in range(25):  # give the model up to ~5s to release VRAM + the port
            if not _pids_on_port(a.port):
                break
            time.sleep(0.2)
        for t in _pids_on_port(a.port):  # forceful for stragglers
            _signal_pid(t, signal.SIGKILL)
        print(f"stopped (pid {', '.join(str(t) for t in targets)})")
        return
    if a.status:
        p = pid()
        # Probe the port too — a server started another way (make start, bare
        # kas-server) won't be in our pidfile but is still serving.
        try:
            m = httpx.get(base + "/v1/models", timeout=2).json()["data"][0]["id"]
            up = True
        except Exception:
            m, up = None, False
        if p and up:
            print(f"running (pid {p}) · {m} · {base}")
        elif up:
            print(f"running (not daemon-managed) · {m} · {base}")
        elif p:
            print(f"process {p} alive but not responding on {base} (still loading?)")
        else:
            print("not running")
        return
    if a.logs:
        subprocess.run(["tail", "-f", str(logf)])
        return

    if a.model:
        os.environ["KAS_MODEL"] = a.model
    if a.quant:  # forwarded to the spawned server via env (see _spawn_server)
        os.environ["KAS_GGUF_QUANT"] = a.quant

    if not a.daemon:  # foreground: become the server (the kas-server process)
        from server import cli as server_cli

        sys.argv = ["kas-server", "--port", str(a.port)]
        server_cli.main()
        return

    if pid():
        print(f"already running (pid {pid()}) — `kas serve --stop` first")
        return
    # An untracked listener (bare kas-server, make start, a stale daemon) would make
    # the new server abort on its port preflight — surface that clearly up front
    # rather than as a cryptic "exited early" after the spawn.
    if owners := _pids_on_port(a.port):
        owners_s = ", ".join(str(o) for o in owners)
        print(
            f"port {a.port} already in use (pid {owners_s}) — `kas serve --stop` "
            f"frees it, or use --port <N>"
        )
        return

    # daemonize: spawn the SEPARATE kas-server process, detached, then wait.
    before = _size(logf)
    proc = _spawn_server(a.port)
    print(f"starting kas server (pid {proc.pid}) on {base} — loading model…")
    if _wait_for_server(base, proc, logf):
        print(f"ready: {base}  (logs: kas serve --logs · stop: kas serve --stop)")
    else:
        print(f"the server didn't start: {_failure_reason(logf, before)}\nfull log: {logf}")


def make_client(base_url: str) -> anthropic.Anthropic:
    """The server pings every few seconds during long prefills, so the stream never
    goes silent (the read timeout is per gap, not total), and max_retries reconnects
    on a dropped connection. The timeout is the SDK's own class: SDK 2 moved to
    httpx2 and refuses an httpx.Timeout."""
    return anthropic.Anthropic(
        base_url=base_url,
        api_key="local",
        max_retries=3,
        timeout=anthropic.Timeout(connect=10.0, read=120.0, write=30.0, pool=10.0),
    )


def _build_parser() -> argparse.ArgumentParser:
    """The `kas` (agent) argument parser. Defaults read from config/env so the
    KAS_* envvars and the flags compose."""
    from scripts.version import kas_version

    ap = argparse.ArgumentParser(prog="kas", description="Every option of `kas`.")
    ap.add_argument("--agent", metavar="NAME", help="use one of your agents (see `kas agents`)")
    ap.add_argument("--version", action="version", version=f"kas {kas_version()}")
    ap.add_argument("--yolo", action="store_true", help="run bash commands without confirmation")
    ap.add_argument("--workdir", default=".", help="working directory for tools")
    ap.add_argument(
        "--model", default=config.MODEL, help="model id (default: whatever the server loaded)"
    )
    ap.add_argument("--base-url", default=config.BASE_URL, help="inference server URL")
    ap.add_argument(
        "--max-tokens", type=int, default=config.MAX_TOKENS, help="output token cap per response"
    )
    ap.add_argument(
        "--compact-at",
        type=int,
        default=config.COMPACT_AT,
        help="auto-compact context past this many input tokens (0 disables)",
    )
    ap.add_argument("--plain", action="store_true", help="plain REPL instead of the TUI")
    ap.add_argument(
        "--checkpoint",
        action="store_true",
        help="commit per-turn checkpoints even when workdir is a pre-existing repo",
    )
    ap.add_argument(
        "--net",
        action="store_true",
        default=os.environ.get("KAS_NET") == "1",
        help="enable web_search/web_fetch (off by default — kas is offline)",
    )
    ap.add_argument(
        "--memory",
        dest="memory",
        action=argparse.BooleanOptionalAction,
        default=os.environ.get("KAS_MEMORY", "1") != "0",
        help="recall tool — local memory over code/docs/sessions "
        "(on by default; --no-memory to disable)",
    )
    ap.add_argument(
        "--sandbox",
        action="store_true",
        default=os.environ.get("KAS_SANDBOX") == "1",
        help="(gated) real sandboxing is a future microVM-isolation extension; the "
        "old file-tools-only jail was removed because bash escaped it (false security)",
    )
    ap.add_argument(
        "--art",
        action="store_true",
        default=os.environ.get("KAS_ART") == "1",
        help="enable generate_image (local FLUX via mflux; needs the 'art' extra)",
    )
    ap.add_argument(
        "--theme",
        default=os.environ.get("KAS_THEME", "amber"),
        help="initial TUI colour theme: amber (default), matrix, ice, fire, neon, "
        "synthwave, rainbow, purple, mono (also switchable live with /theme)",
    )
    ap.add_argument(
        "--mdui",
        choices=["off", "md", "rules", "all"],
        default=os.environ.get("KAS_MDUI", "off"),
        help="EXPERIMENTAL markdown UI (default off, while the rich rendering is "
        "stabilised): md=render answers as markdown, rules=you/kas turn separators, "
        "all=both",
    )
    ap.add_argument(
        "--mouse-select",
        action=argparse.BooleanOptionalAction,
        default=os.environ.get("KAS_MOUSE_SELECT", "1") != "0",
        help="mouse text-selection in the output view (on by default; "
        "--no-mouse-select if it misbehaves in your terminal)",
    )
    ap.add_argument(
        "--resume",
        nargs="?",
        const="__latest__",
        metavar="SESSION_ID",
        help="resume a saved session (latest for this workdir if no id given)",
    )
    ap.add_argument("--sessions", action="store_true", help="list resumable sessions and exit")
    ap.add_argument("task", nargs="*", help="optional one-shot task; omit for interactive mode")
    return ap


def _run_plain_repl(client, io, runner, store, messages: list, workdir, resume_hint) -> None:
    """The --plain / non-TTY REPL: read lines, handle a small command set, and
    run a turn per message. resume_hint() prints the resume command on exit."""
    print("REPL commands: /yolo  /status  exit · at a confirm prompt: y / N / a=always")
    while True:
        try:
            user = input("\nyou> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            resume_hint()
            return
        if not user or user in ("exit", "quit"):
            resume_hint()
            return
        if user.startswith("/"):
            if user == "/yolo":
                runner.yolo = not runner.yolo
                state = (
                    "ON — commands run without confirmation"
                    if runner.yolo
                    else "OFF — commands need approval"
                )
                print(f"yolo {state}")
            elif user == "/status":
                print(
                    f"model={config.MODEL}  yolo={runner.yolo}  "
                    f"workdir={runner.workdir}  turns={len(messages)}"
                )
            elif user == "/ctx" or user.startswith("/ctx "):
                from agent.core.compaction import ctx_command

                print(ctx_command(runner.ctx, user[len("/ctx") :]))
            elif user == "/art":
                runner.art = not runner.art
                print(
                    f"image generation {'ON (needs mflux: uv add mflux)' if runner.art else 'OFF'}"
                )
            elif user == "/kv" or user.startswith("/kv "):
                print(runner.kv_status(user[len("/kv") :]))
            elif user == "/self-skill":
                from agent.core.self_skill import self_skill

                self_skill(client, io, config.MODEL, workdir, max_tokens=config.MAX_TOKENS)
            elif user == "/spec":
                from agent.core.spec import PROJECT_KINDS, spec_seed

                for i, k in enumerate(PROJECT_KINDS, 1):
                    print(f"  {i}) {k}")
                try:
                    pick = int(input("what are you building? #: ")) - 1
                    kind = PROJECT_KINDS[pick]
                except (ValueError, IndexError, EOFError):
                    print("cancelled")
                    continue
                messages.append({"role": "user", "content": spec_seed(kind)})
                try:
                    agent_turn(client, messages, runner, io, store=store)
                except anthropic.APIError as exc:
                    print(f"\n[api error] {exc}", file=sys.stderr)
                finally:
                    store.save_transcript(messages, config.MODEL)
                continue
            elif (name := user[1:].split(" ", 1)[0]) in runner.skills.skills:
                prompt = runner.skills.render(name, user[len(name) + 1 :].strip())
                _repl_turn(client, io, runner, store, messages, prompt)
            else:
                print(
                    "commands: /<skill>  /yolo  /ctx [<tokens>|max|auto|valve on|valve off]  "
                    "/kv  /art  /status  exit"
                )
            continue
        _repl_turn(client, io, runner, store, messages, user)


def _repl_turn(client, io, runner, store, messages, text: str) -> None:
    admitted = admit_prompt(runner.hooks, io, text)
    if admitted is None:
        return
    messages.append({"role": "user", "content": admitted})
    try:
        agent_turn(client, messages, runner, io, store=store)
    except anthropic.APIError as exc:
        print(f"\n[api error] {exc}", file=sys.stderr)
    finally:
        store.save_transcript(messages, config.MODEL)


def _hooks_main(argv: list[str]) -> int:
    """`kas hooks [trust]` / `kas skills`: inspect without starting a session."""
    runner = HookRunner(pathlib.Path.cwd(), ConsoleIO(config.BASE_URL))
    print("\n".join(runner.describe()))
    if argv[:1] == ["trust"]:
        # Shown first, then approved: the same bytes, read once.
        print("trusted" if runner.trust_project() else "nothing waiting for approval")
    return 0


def main() -> None:
    # subcommands: `kas serve ...`, `kas doctor ...`, `kas agent ...` (bare `kas` = agent)
    if sys.argv[1:] in (["help"], ["-h"], ["--help"]):
        print(HELP, end="")
        return
    if sys.argv[1:] == ["help", "all"]:
        _build_parser().print_help()
        return
    if len(sys.argv) > 1 and sys.argv[1] == "agents":
        sys.exit(agents.main(sys.argv[2:]))
    if len(sys.argv) > 1 and sys.argv[1] == "serve":
        serve_main(sys.argv[2:])
        return
    if len(sys.argv) > 1 and sys.argv[1] == "doctor":
        from scripts.doctor import main as doctor_main

        sys.exit(doctor_main(sys.argv[2:]))
    if len(sys.argv) > 1 and sys.argv[1] == "models":
        from scripts.models import main as models_main

        sys.exit(models_main(sys.argv[2:]))
    if len(sys.argv) > 1 and sys.argv[1] == "hooks":
        sys.exit(_hooks_main(sys.argv[2:]))
    if len(sys.argv) > 1 and sys.argv[1] == "parley":  # opt-in; see adapters/parley.py
        from .adapters.parley import main as parley_main

        sys.exit(parley_main(sys.argv[2:]))
    if len(sys.argv) > 1 and sys.argv[1] == "skills":
        print("\n".join(SkillStore(pathlib.Path.cwd()).describe()))
        return
    if len(sys.argv) > 1 and sys.argv[1] == "agent":
        del sys.argv[1]  # strip so the agent parser sees the rest

    args = _build_parser().parse_args()
    if args.sandbox:
        # Honest gate: a file-tools-only jail gave false security (bash escaped
        # it), so it was removed. True isolation is a future microVM extension.
        sys.exit(
            "sandbox mode is gated behind the microVM isolation extension, which isn't "
            "built yet. kas refuses --sandbox rather than imply a containment it can't "
            "enforce (bash would still reach the rest of the system). Run without it."
        )
    workdir = pathlib.Path(args.workdir).resolve()
    agent = None
    if args.agent:
        known = agents.load(workdir)
        agent = known.get(args.agent)
        if agent is None:
            have = f"you have: {', '.join(known)}" if known else "you have none yet"
            sys.exit(f"no agent named {args.agent!r}; {have}. Make one: kas agents new NAME")
    wanted_model = args.model or (agent.model if agent else None)
    config.MAX_TOKENS = args.max_tokens
    config.COMPACT_AT = args.compact_at
    config.BASE_URL = args.base_url
    served, context_limit = served_info(config.BASE_URL)
    if served is None:
        # Server down: offer to start a local one (interactive TTY only).
        served, context_limit = _offer_to_start_server(config.BASE_URL, wanted_model)
    config.MODEL = wanted_model or served
    if config.MODEL is None:
        sys.exit(f"server at {config.BASE_URL} is not reachable — start it with: kas serve")

    if args.sessions:
        sessions = SessionStore.sessions(workdir)
        if not sessions:
            print(f"no saved sessions under {workdir}/.agent/sessions/")
            return
        for s in sessions:
            print(f"{s['id']}  {s['updated']}  {s['messages']:>3} msgs  {s['title']}")
        print(f"\nresume with: kas --resume SESSION_ID --workdir {workdir}")
        return

    client = make_client(config.BASE_URL)

    messages: list = []
    store = None
    if args.resume:
        wanted = None if args.resume == "__latest__" else args.resume
        store, messages = SessionStore.resume(workdir, wanted)
        if store is None:
            sys.exit(
                f"no resumable session{f' {wanted!r}' if wanted else ''} "
                f"under {workdir}/.agent/sessions/"
            )
        print(f"resumed session {store.id} ({len(messages)} messages)")
    if store is None:
        store = SessionStore(workdir)

    def print_resume_hint() -> None:
        """On exit, show how to pick this session back up."""
        if not messages:
            return  # nothing was said this session — nothing to resume
        cmd = f"kas --resume {store.id}"
        if agent:
            cmd += f" --agent {agent.name}"
        if workdir != pathlib.Path.cwd():
            cmd += f" --workdir {workdir}"
        print(f"\nresume this session with:\n  {cmd}")

    from scripts.banner import print_console

    about = f"{f'agent {agent.name} · ' if agent else ''}workdir {workdir} · yolo {args.yolo}"
    if args.task:  # one-shot
        io = ConsoleIO(config.BASE_URL)
        runner = ToolRunner(
            workdir,
            yolo=args.yolo,
            io=io,
            checkpoint=args.checkpoint,
            net=args.net,
            rag=args.memory,
            context_limit=context_limit,
            compact_at=config.COMPACT_AT,
            art=args.art,
            agent=agent,
        )
        print_console(model=config.MODEL, extra=about)
        runner.hooks.session_id = store.id
        for line in runner.hooks.warnings():
            io.notice(f"[{line}]")
        task = admit_prompt(runner.hooks, io, " ".join(args.task))
        if task is None:
            sys.exit(1)
        messages.append({"role": "user", "content": task})
        try:
            agent_turn(client, messages, runner, io, store=store)
        finally:
            store.save_transcript(messages, config.MODEL)
            runner.hooks.end_session()
        return

    if not args.plain and sys.stdin.isatty():  # interactive: TUI with steering
        from agent.tui import AgentApp

        AgentApp(
            client=client,
            model=config.MODEL,
            base_url=config.BASE_URL,
            workdir=workdir,
            yolo=args.yolo,
            max_tokens=config.MAX_TOKENS,
            compact_at=config.COMPACT_AT,
            store=store,
            messages=messages,
            checkpoint=args.checkpoint,
            net=args.net,
            rag=args.memory,
            context_limit=context_limit,
            art=args.art,
            agent=agent,
            theme=args.theme,
            mdui=args.mdui,
            mouse_select=args.mouse_select,
        ).run()
        print_resume_hint()
        return

    # plain REPL fallback
    io = ConsoleIO(config.BASE_URL)
    runner = ToolRunner(
        workdir,
        yolo=args.yolo,
        io=io,
        checkpoint=args.checkpoint,
        net=args.net,
        rag=args.memory,
        context_limit=context_limit,
        compact_at=config.COMPACT_AT,
        art=args.art,
        agent=agent,
    )
    print_console(model=config.MODEL, extra=about)
    runner.hooks.session_id = store.id
    for line in runner.hooks.warnings():
        io.notice(f"[{line}]")
    try:
        _run_plain_repl(client, io, runner, store, messages, workdir, print_resume_hint)
    finally:
        runner.close()
