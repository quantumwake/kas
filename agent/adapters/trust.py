"""The settings files that hold hooks, and whether we may act on them.

    ~/.kas/settings.json            yours, always used
    <workdir>/.kas/settings.json    the project's, used only once you trust it

A project's hooks are shell commands that came with the checkout, so running them
unasked would let any cloned repo execute code. Trust is recorded per file AND
content: an edit, by a pull or by the agent itself, needs a new approval.
"""

import hashlib
import json
import os
import pathlib


def user_dir() -> pathlib.Path:
    return pathlib.Path(os.environ.get("KAS_HOME") or pathlib.Path.home() / ".kas")


def user_settings() -> pathlib.Path:
    return user_dir() / "settings.json"


def project_settings(workdir) -> pathlib.Path:
    return pathlib.Path(workdir).resolve() / ".kas" / "settings.json"


def _trust_file() -> pathlib.Path:
    return user_dir() / "trusted.json"


def _trusted() -> dict:
    try:
        data = json.loads(_trust_file().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def digest(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def is_trusted(path: pathlib.Path, raw: bytes) -> bool:
    return _trusted().get(str(path)) == digest(raw)


def trust(path: pathlib.Path, raw: bytes) -> None:
    """Record approval of exactly these bytes (the ones the user was shown)."""
    data = {**_trusted(), str(path): digest(raw)}
    _trust_file().parent.mkdir(parents=True, exist_ok=True)
    tmp = _trust_file().with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
    os.replace(tmp, _trust_file())


def is_protected(path: pathlib.Path) -> bool:
    """Files the agent's file tools must not write: they decide what runs without
    asking. (bash can still reach them, behind its own confirmation.)"""
    real = path.resolve()
    return real in (user_settings().resolve(), _trust_file().resolve())
