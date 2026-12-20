"""Characterization tests for GitWorkspace: the per-turn checkpoint policy.
Runs in a throwaway temp dir (outside any repo) so ready() takes the "init a
fresh repo" path. No model or server needed.

Run:  uv run python tests/test_git.py
"""

import os
import pathlib
import subprocess
import sys
import tempfile

sys.path.insert(0, ".")

from agent.adapters.workspace.git import GitWorkspace

# Make `git commit` work without relying on the machine's global git identity
# (CI runners have none). GitWorkspace inherits this process environment.
os.environ.setdefault("GIT_AUTHOR_NAME", "kas-test")
os.environ.setdefault("GIT_AUTHOR_EMAIL", "kas-test@example.com")
os.environ.setdefault("GIT_COMMITTER_NAME", "kas-test")
os.environ.setdefault("GIT_COMMITTER_EMAIL", "kas-test@example.com")


class FakeIO:
    def __init__(self) -> None:
        self.notices: list[str] = []

    def notice(self, msg: str) -> None:
        self.notices.append(msg)


tmp = pathlib.Path(tempfile.mkdtemp())
io = FakeIO()
gw = GitWorkspace(tmp, io)

# --- ready(): a fresh dir gets initialized as a workspace repo --------------
assert gw.ready() is True
assert (tmp / ".agent" / "workspace-repo").exists()  # marker written
assert (tmp / ".gitignore").exists()  # default gitignore written
assert any("workspace repo initialized" in n for n in io.notices), io.notices
print("ready/init: OK")

# --- checkpoint(): only mutating turns with real changes commit ------------
assert gw.checkpoint(False, "noop") is None  # not mutating -> no commit

(tmp / "file.py").write_text("print(1)\n")
sha = gw.checkpoint(True, "add file")
assert sha and len(sha) >= 4, sha  # a real change -> short sha
print(f"checkpoint commit: OK ({sha})")

# mutated flag set but nothing changed since the last commit -> None
assert gw.checkpoint(True, "again") is None
print("no-op checkpoint: OK")

# --- ready() is decided once (cached) --------------------------------------
assert gw.ready() is True

# --- a user's OWN repo is hands-off ----------------------------------------
# Regression: a workdir with its own .git (but no marker) used to count as ours,
# so every mutating turn ran `git add -A` + commit on the user's branch.


def user_repo() -> pathlib.Path:
    d = pathlib.Path(tempfile.mkdtemp())
    subprocess.run(["git", "init", "-q"], cwd=d, check=True)
    (d / "mine.txt").write_text("v1")
    subprocess.run(["git", "add", "-A"], cwd=d, check=True)
    subprocess.run(["git", "commit", "-qm", "user commit"], cwd=d, check=True)
    (d / "wip.txt").write_text("uncommitted user work")
    (d / ".env").write_text("SECRET=1")
    (d / "assets" / "generated").mkdir(parents=True)
    (d / "assets" / "generated" / "x.mp4").write_bytes(b"render")
    return d


def log(d: pathlib.Path, *args: str) -> str:
    return subprocess.run(
        ["git", "log", *args], cwd=d, capture_output=True, text=True, check=True
    ).stdout


repo = user_repo()
for where in (repo, repo / "assets"):  # the root, and a subdirectory of it
    assert GitWorkspace(where, io).checkpoint(True, "prompt") is None
assert log(repo, "--format=%s").split("\n")[:-1] == ["user commit"]
assert not (repo / ".agent").exists()  # no marker planted either
print("user repo untouched: OK")

# --checkpoint opts in, but secrets and rendered media still stay out
assert GitWorkspace(repo, io, force_checkpoint=True).checkpoint(True, "prompt")
assert log(repo, "-1", "--name-only", "--format=").split() == ["wip.txt"]
print("--checkpoint excludes secrets + renders: OK")
print("all git tests passed")
