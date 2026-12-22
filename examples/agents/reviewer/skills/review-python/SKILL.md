---
name: review-python
description: How to review Python code here. Use before reviewing any Python file.
---
1. See what changed: `git diff`, or read the files you were given.
2. Read each changed function with its callers.
3. Check these first: empty input, None, off-by-one, mutable default arguments,
   exceptions that hide errors, files left open.
4. Try each suspicion with `python3 -c "..."`. Drop it if you can't make it fail.
