from rich.text import Text

from .base import Command


class SkillsCommand(Command):
    name = "/skills"
    summary = "list skills (run one with /<name>)"
    subcommands = (("reload", "rescan the skill folders"),)

    def run(self, app, arg: str) -> None:
        if arg.strip().lower() == "reload":
            app.runner.skills.reload()
        lines = app.runner.skills.describe()
        app.body_write(Text("skills\n" + "\n".join(lines), style="yellow"))
