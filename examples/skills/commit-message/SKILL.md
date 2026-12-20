---
name: commit-message
description: Write a commit message for the staged changes. Use before any git commit.
---

1. Run `git diff --cached --stat`, then `git diff --cached` for the files that matter.
2. If nothing is staged, say so and stop.
3. Write a subject line under 72 characters that says what changed for a user of the
   code, in the imperative ("fix", "add"). Add a body only if the reason isn't obvious.
4. Show the message and wait. Commit only when asked to. $ARGUMENTS
