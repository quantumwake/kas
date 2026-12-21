from .base import Command


class PauseCommand(Command):
    name = "/pause"
    summary = "save and quit; continue later with kas --resume"
    group = "Chat"

    def run(self, app, arg: str) -> None:
        app.action_pause()
