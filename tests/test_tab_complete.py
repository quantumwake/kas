"""Tab-completion of /commands through the REAL Input widget (Textual run_test).

Verifies Tab beats focus-navigation and drives the shell-style completion:
extend to the shared prefix, trail a space when a subcommand follows, and list
options at a branch point. No server (dead port); worker threads are daemons.

Run:  uv run python tests/test_tab_complete.py
"""

import asyncio
import pathlib
import sys
import tempfile

sys.path.insert(0, ".")

import anthropic

from agent.tui import AgentApp


async def _t() -> None:
    client = anthropic.Anthropic(base_url="http://127.0.0.1:9", api_key="local", max_retries=0)
    app = AgentApp(
        client=client,
        model="m",
        base_url="http://127.0.0.1:9",
        workdir=pathlib.Path(tempfile.mkdtemp()),
        yolo=False,
    )
    inp = None

    async def tab(value: str) -> str:
        inp.value = value
        inp.cursor_position = len(value)
        await pilot.press("tab")
        await pilot.pause(0.05)
        return inp.value

    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause(0.3)
        inp = app.query_one("#input")

        # unique prefix completes fully, no trailing space (takes no arg)
        assert await tab("/comp") == "/compact", inp.value
        print("unique prefix -> full completion: OK")

        # shared prefix among many: extend + trail a space (a subcommand follows)
        assert await tab("/hoo") == "/hooks ", inp.value
        print("trailing space before a subcommand: OK")

        # a command that takes args trails a space so you can type the arg
        assert await tab("/memory") == "/memory ", inp.value
        # at the branch point (/memory search | on | off) Tab lists, leaves value
        before = inp.value
        body_lines_before = len(app.query_one("#body").lines)
        out = await tab("/memory ")
        assert out == before, "listing options must not change the input"
        assert len(app.query_one("#body").lines) > body_lines_before, "options were listed"
        print("branch point lists options: OK")

        # a non-command line: Tab is a no-op for completion (focus nav untouched)
        inp.value = "hello"
        inp.cursor_position = 5
        await pilot.press("tab")
        await pilot.pause(0.05)
        assert inp.value == "hello"
        print("non-command Tab left alone: OK")

        # the live menu: shown while a /command is typed, arrows pick, Esc clears it
        menu, body = app.query_one("#menu"), app.query_one("#body")
        inp.value = "/th"
        await pilot.pause(0.05)
        assert menu.display and menu.picked() is None
        lines = len(body.lines)
        await pilot.press("escape")
        await pilot.pause(0.05)
        assert not menu.display and inp.value == "" and len(body.lines) == lines
        inp.value = "/stat"  # /stats, then /status
        await pilot.pause(0.05)
        await pilot.press("down", "down", "up")
        await pilot.pause(0.05)
        assert menu.picked() == "/stats"
        await pilot.press("enter")
        await pilot.pause(0.1)
        assert app.stats_on and not menu.display and inp.value == ""
        print("live menu: OK")


asyncio.run(_t())
print("all tab-complete tests passed")
