from rich.text import Text

from .base import Command


class StatusCommand(Command):
    name = "/status"
    summary = "model, agent, folder, settings and tokens used"
    group = "Chat"

    def run(self, app, arg: str) -> None:
        agent = app.runner.agent.name if app.runner.agent else "-"
        app.body_write(
            Text(
                f"model={app.model}  agent={agent}  yolo={app.runner.yolo}  rag={app.runner.rag}  "
                f"net={app.runner.net}  workdir={app.workdir}  turns={app.turns}",
                style="yellow",
            )
        )
        total = app.tok_in + app.tok_out
        app.body_write(
            Text(
                f"tokens: {app.tok_in} in · {app.tok_out} out · "
                f"{app.tok_cache_read} cached (read) · {app.tok_cache_create} cached (write) · "
                f"{total} total",
                style="#c792ea",
            )
        )
