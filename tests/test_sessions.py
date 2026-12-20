"""Session storage: saves are atomic, and an unreadable transcript is reported as
"no session" instead of crashing --resume. No model needed.

Run:  uv run python tests/test_sessions.py
"""

import pathlib
import sys
import tempfile

sys.path.insert(0, ".")

from agent.adapters.storage.filesystem import SessionStore

work = pathlib.Path(tempfile.mkdtemp())
store = SessionStore(work)
store.save_transcript([{"role": "user", "content": "hi"}], "m")
resumed, messages = SessionStore.resume(work)
assert resumed.id == store.id and messages == [{"role": "user", "content": "hi"}]
assert [p.name for p in store.dir.iterdir()] == ["transcript.json"]  # no .tmp left over


class Unserialisable:
    def __str__(self) -> str:
        raise RuntimeError("boom")


try:
    store.save_transcript([{"role": "user", "content": Unserialisable()}], "m")
except Exception:
    pass
assert SessionStore.resume(work)[1] == messages, "a failed save must not damage the last good one"
print("atomic save: OK")

(store.dir / "transcript.json").write_text('{"messages": [')
assert SessionStore.resume(work, store.id) == (None, None)
print("corrupt transcript: OK")
print("all session tests passed")
