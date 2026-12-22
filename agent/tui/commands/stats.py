from rich.text import Text

from .base import Command


class StatsCommand(Command):
    name = "/stats"
    summary = "show or hide speed, memory and context use"
    group = "Chat"

    def run(self, app, arg: str) -> None:
        panel = app.query_one("#topstats")
        panel.display = not panel.display
        app.stats_on = panel.display
        app.body_write(Text(f"stats panel {'on' if panel.display else 'off'}", style="yellow"))
