"""Example PreToolUse hook: refuse force-pushes, ask before any other push.

kas sends the event as JSON on stdin. Exit 2 blocks, and the model reads stderr.
A text match like this catches accidents, not a determined bypass.
"""

import json
import sys

command = json.load(sys.stdin)["tool_input"].get("command", "")

if "git push" in command and ("--force" in command or " -f" in command):
    print("Force-pushing is not allowed here. Push normally, or ask the user.", file=sys.stderr)
    sys.exit(2)

if "git push" in command:
    verdict = {"permissionDecision": "ask", "permissionDecisionReason": "this pushes to a remote"}
    print(json.dumps({"hookSpecificOutput": verdict}))
