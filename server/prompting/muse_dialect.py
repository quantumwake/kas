"""Meta Muse (Glimmer / Spark): every assistant message is addressed to someone.

    <|start|>assistant to=self<|message|>private reasoning<|eom|>
    <|start|>assistant to=commentary<|message|>progress note<|eom|>
    <|start|>assistant to=bash<|message|><atem:function_calls>
    <atem:invoke name="bash">
    <atem:parameter name="command">ls</atem:parameter>
    </atem:invoke>
    </atem:function_calls><|eot|>

The RECIPIENT carries the meaning: self -> thinking, commentary/user -> text, a
tool name -> a call. <|eom|> ends a message and the turn goes on; <|eot|> ends
the turn (an EOS token, so normally withheld from the stream).

The text tower interleaves sliding-window layers (window 2048), whose caches can't
be trimmed once they rotate. So this is a continuation dialect: a re-render that
differs by one token would re-prefill the whole transcript.
"""

import os
import re
from typing import Any

from .wire import Schemas, new_tool_use_id

_OPEN, _CLOSE = "<atem:function_calls>", "</atem:function_calls>"
_RECIPIENT = re.compile(r"to=(\S+)")
_INVOKE = re.compile(r'<atem:invoke name="([^"]*)">(.*?)(?:</atem:invoke>|\Z)', re.S)
_PARAM = re.compile(r'<atem:parameter name="([^"]*)">(.*?)</atem:parameter>', re.S)


def _unescape_attr(value: str) -> str:
    for entity, char in (("&gt;", ">"), ("&lt;", "<"), ("&#39;", "'"), ("&quot;", '"')):
        value = value.replace(entity, char)
    return value.replace("&amp;", "&")  # last, or "&amp;lt;" would unescape twice


def _esc(value: str) -> str:
    """The template's own neutralising of control sequences in caller text, so a
    tool result can't forge a message boundary."""
    return value.replace("<|", "< |").replace("<image>", "< image>").replace("<video>", "< video>")


def _esc_header(value: str) -> str:
    return _esc(value).replace("\r", " ").replace("\n", " ")


def _esc_attr(value: str) -> str:
    value = _esc_header(value).replace("&", "&amp;").replace('"', "&quot;")
    return value.replace("'", "&#39;").replace("<", "&lt;").replace(">", "&gt;")


class MuseDialect:
    name = "muse"
    supports_continuation = True
    template_kwargs: dict = {}
    text_markers = {"<|eom|>": "header", "<|start|>": "header", _OPEN: "tool_call"}
    header_close = "<|message|>"
    think_close = "<|eom|>"
    tool_open, tool_close = _OPEN, _CLOSE
    # GGUF backstop: a leaked turn-end marker stops generation as a string too.
    stop_strings = ("<|eot|>", "<|end_of_text|>")

    def render_kwargs(self, thinking: bool) -> dict[str, Any]:
        """Muse can't switch reasoning off, only down. The template's own default is
        its maximum (xhigh), which on a local GPU means minutes before a tool call."""
        effort = os.environ.get("KAS_REASONING_EFFORT", "medium") if thinking else "low"
        return {"reasoning_effort": effort}

    def initial_state(self, thinking_enabled: bool) -> str:
        return "header"  # the generation prompt stops right after "<|start|>assistant"

    def header_state(self, header: str) -> str:
        m = _RECIPIENT.search(header)
        to = m.group(1) if m else "user"
        if to == "self":
            return "think"
        return "text" if to in ("user", "commentary") else "tool_text"

    def continuation_tail(
        self, results: list[tuple[str, str]], texts: list[str], thinking: bool
    ) -> str | None:
        """Byte-for-byte what chat_template.jinja renders for these messages."""
        parts = ["<|eot|>"]
        for name, content in results:
            parts.append(
                f"<|start|>tool {_esc_header(name)}<|message|>"
                f'<tool_output name="{_esc_attr(name)}">\n{_esc(content)}\n</tool_output><|eot|>'
            )
        if texts:
            joined = "\n\n".join(texts)
            if not joined.strip():
                return None
            parts.append(f"<|start|>user<|message|>{_esc(joined)}<|eot|>")
        parts.append("<|start|>assistant")
        return "".join(parts)

    def assistant_entry(
        self, texts: list[str], reasoning: list[str], tool_calls: list[dict]
    ) -> dict:
        entry: dict[str, Any] = {"role": "assistant", "content": "\n\n".join(texts)}
        if reasoning:
            entry["reasoning"] = "\n\n".join(reasoning)
        if tool_calls:
            entry["tool_calls"] = tool_calls
        return entry

    def parse_tool_body(self, body: str, schemas: Schemas | None) -> list[dict]:
        from .dialects import _coerce

        calls = []
        for name, inner in _INVOKE.findall(body):
            name = _unescape_attr(name).strip()
            # It sometimes writes `read` as `read.read`, in the template's
            # namespace.function form, though the tool has no namespace.
            if schemas and name not in schemas and name.rpartition(".")[2] in schemas:
                name = name.rpartition(".")[2]
            types = (schemas or {}).get(name, {})
            args = {
                (key := _unescape_attr(k)): _coerce(v, types.get(key))
                for k, v in _PARAM.findall(inner)
            }
            if name:
                calls.append({"id": new_tool_use_id(), "name": name, "input": args})
        if not calls:
            raise ValueError("no <atem:invoke name=...> in tool call")
        return calls

    def wrap_failed_call(self, body: str) -> str:
        return f"{_OPEN}{body}{_CLOSE}"
