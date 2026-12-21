from rich.text import Text

from .base import Command


class HooksCommand(Command):
    name = "/hooks"
    summary = "your commands that run around its actions"
    group = "Agent"
    subcommands = (
        ("trust", "approve this project's hooks, as listed"),
        ("reload", "re-read the settings files"),
    )

    def run(self, app, arg: str) -> None:
        hooks, verb = app.runner.hooks, arg.strip().lower()
        if verb == "trust":
            done = hooks.trust_project()
            note = "project hooks trusted" if done else "no project hooks are waiting for approval"
            app.body_write(Text(note, style="yellow"))
        elif verb == "reload":
            hooks.reload()
        app.body_write(Text("hooks\n" + "\n".join(hooks.describe()), style="yellow"))
