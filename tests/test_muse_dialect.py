"""Muse (Glimmer/Spark) dialect: recipient-addressed messages -> thinking, text
and tool calls, and the continuation tail. No model needed.

Run:  uv run python tests/test_muse_dialect.py
"""

import sys

sys.path.insert(0, ".")

from server.prompting import MuseDialect, StreamParser, detect_dialect

SCHEMAS = {"write_file": {"path": "string", "append": "boolean"}, "wait": {"secs": "integer"}}
STREAM = (
    " to=self<|message|>I should look.<|eom|>"
    "<|start|>assistant to=commentary<|message|>Writing the file.<|eom|>"
    "<|start|>assistant to=write_file<|message|><atem:function_calls>\n"
    '<atem:invoke name="write_file">\n'
    '<atem:parameter name="path">a.py</atem:parameter>\n'
    '<atem:parameter name="content">  if a < b && c:\n    pass\n</atem:parameter>\n'
    '<atem:parameter name="append">true</atem:parameter>\n'
    "</atem:invoke>\n</atem:function_calls><|eom|>"
    '<|start|>assistant to=wait<|message|><atem:function_calls>\n<atem:invoke name="wait">\n'
    '<atem:parameter name="secs">3</atem:parameter>\n</atem:invoke>\n</atem:function_calls>'
)


d0 = MuseDialect()


def run(stream: str, size: int) -> tuple[str, str, list]:
    p = StreamParser(MuseDialect(), schemas=SCHEMAS, thinking=True)
    events = []
    for i in range(0, len(stream), size):
        events += p.feed(stream[i : i + size])
    events += p.flush()
    joined = {k: "".join(v for kind, v in events if kind == k) for k in ("thinking", "text")}
    return joined["thinking"], joined["text"], [v for k, v in events if k == "tool_use"]


for size in (1, 3, 7, 10_000):  # markers split at every possible place
    thinking, text, calls = run(STREAM, size)
    assert thinking == "I should look.", (size, thinking)
    assert text.strip() == "Writing the file.", (size, text)
    assert [c["name"] for c in calls] == ["write_file", "wait"], (size, calls)
    # string values keep their whitespace exactly; typed ones are coerced
    assert calls[0]["input"] == {
        "path": "a.py",
        "content": "  if a < b && c:\n    pass\n",
        "append": True,
    }
    assert calls[1]["input"] == {"secs": 3}
print("parse thinking + text + parallel calls: OK")

# `wait.wait` for a tool that has no namespace; a real dotted name is left alone
dotted = STREAM.replace('name="wait"', 'name="wait.wait"')
assert run(dotted, 5)[2][1]["name"] == "wait"
call = '\n<atem:invoke name="{}">\n</atem:invoke>\n'
assert d0.parse_tool_body(call.format("a.b"), {"a.b": {}, "b": {}})[0]["name"] == "a.b"
assert d0.parse_tool_body(call.format("x.y"), {"b": {}})[0]["name"] == "x.y"
print("namespaced tool names: OK")

two = " to=commentary<|message|>Checking.<|eom|><|start|>assistant to=user<|message|>Done."
assert run(two, 4)[1] == "Checking.\n\nDone."  # two messages, not "Checking.Done."
assert run(" to=user<|message|>Hi", 2)[1] == "Hi"
assert run(" to=us", 2) == ("", "", [])  # cut off inside a header: nothing leaks
print("message boundaries: OK")

d = MuseDialect()
assert d.continuation_tail([("bash", "ok <|eot|> x")], ["go on"], True) == (
    '<|eot|><|start|>tool bash<|message|><tool_output name="bash">\nok < |eot|> x\n</tool_output>'
    "<|eot|><|start|>user<|message|>go on<|eot|><|start|>assistant"
)
assert d.continuation_tail([], ["  "], True) is None
print("continuation tail (control sequences neutralised): OK")

assert detect_dialect("x <atem:function_calls> y", "m").name == "muse"
assert detect_dialect(None, "unsloth/Muse-Glimmer-1.5-30B-GGUF").name == "muse"
print("detection: OK")
print("all muse dialect tests passed")
