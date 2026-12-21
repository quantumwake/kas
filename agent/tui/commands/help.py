"""/help: the commands in groups, one line each. /help <command>: how to use one."""

import difflib

from rich.text import Text

from .base import Command

GROUPS = ("Chat", "Agent", "Model", "Images and voice", "Look", "Help")
KEYS = "Esc stop · Ctrl+P save and quit · Ctrl+O write several lines · Ctrl+C copy or quit"


class HelpCommand(Command):
    name = "/help"
    summary = "this list; /help <command> for details"
    group = "Help"
    usage = "[<command>]"

    def run(self, app, arg: str) -> None:
        from . import REGISTRY

        def out(text: str, style: str = "yellow") -> None:
            app.body_write(Text(text, style=style))

        if wanted := arg.strip().lstrip("/"):
            cmd = next((c for c in REGISTRY if c.name == f"/{wanted}"), None)
            if cmd is None:
                self.unknown(app, wanted)
                return
            out(f"{cmd.name} {cmd.usage}".rstrip(), "bold #ffb000")
            out(f"  {cmd.summary}")
            for sub, desc in cmd.subcommands:
                out(f"  {cmd.name} {sub.ljust(12)} {desc}", "dim")
            return
        width = max(len(c.name) for c in REGISTRY)
        for group in GROUPS:
            out(group, "bold #ffb000")
            for c in REGISTRY:
                if c.group == group:
                    out(f"  {c.name.ljust(width)}  {c.summary}")
        out(f"keys: {KEYS}", "dim")

    @staticmethod
    def unknown(app, name: str) -> None:
        from . import REGISTRY

        known = [c.name[1:] for c in REGISTRY] + list(app.runner.skills.skills)
        close = difflib.get_close_matches(name, known, n=1)
        hint = f"did you mean /{close[0]}?" if close else "/help lists the commands"
        app.body_write(Text(f"no command or skill called /{name} · {hint}", style="yellow"))
