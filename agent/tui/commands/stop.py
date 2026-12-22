from .base import Command


class StopCommand(Command):
    name = "/stop"
    summary = "stop the reply (same as Esc)"
    group = "Chat"

    def run(self, app, arg: str) -> None:
        app.action_interrupt()
