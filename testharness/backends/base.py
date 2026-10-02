"""Backend interface plus the chat-template and tool-call plumbing both backends share."""

from __future__ import annotations

import json
import re
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

# Used for models whose chat template has no native tool support. Qwen-style tags, so models
# that have seen those during training (most recent instruct models) follow it readily.
FALLBACK_START = "<tool_call>"
FALLBACK_END = "</tool_call>"

FALLBACK_TOOLS_PROMPT = """\

# Tools

You can call these tools. Each is described as a JSON function signature:
{tools}

To call a tool, reply with a block like this and nothing after it:
<tool_call>
{{"name": "<tool name>", "arguments": {{<arguments as JSON>}}}}
</tool_call>
Tool results come back in the next message inside <tool_response> tags."""


@dataclass
class ToolCall:
    name: str
    arguments: dict[str, Any]


@dataclass
class Generation:
    text: str
    prompt_tokens: int  # tokens actually processed this call (after any prompt-cache reuse)
    total_prompt_tokens: int
    generated_tokens: int
    seconds: float


OnText = Callable[[str], None]


class ChatFormat:
    """Renders messages + tools to a prompt and extracts tool calls from generated text.

    With `native=True` the tokenizer's own chat template handles tools (and `start`/`end`/`parser`
    come from the model family's tool format). Otherwise tools are described in the system prompt
    and calls use the <tool_call>{json}</tool_call> convention above.
    """

    def __init__(self, hf_tokenizer, native: bool, start: str | None = None, end: str | None = None,
                 parser: Callable[[str, Any], Any] | None = None):
        if not getattr(hf_tokenizer, "chat_template", None):
            raise ValueError("this model has no chat template; use an instruct/chat model")
        self.tok = hf_tokenizer
        self.native = native and start is not None
        self.start = start if self.native else FALLBACK_START
        self.end = end if self.native else FALLBACK_END
        self.parser = parser if self.native else None

    def render(self, messages: list[dict], tools: list[dict]) -> str:
        if self.native:
            return self.tok.apply_chat_template(messages, tools=tools or None, add_generation_prompt=True,
                                                tokenize=False)
        messages = [dict(m) for m in messages]
        if tools and messages and messages[0]["role"] == "system":
            specs = "\n".join(json.dumps(t["function"]) for t in tools)
            messages[0]["content"] += FALLBACK_TOOLS_PROMPT.format(tools=specs)
        return self.tok.apply_chat_template(messages, add_generation_prompt=True, tokenize=False)

    def tool_result_messages(self, results: list[tuple[str, str]]) -> list[dict]:
        """`results` is [(tool name, result text)] for one assistant turn."""
        if self.native:
            return [{"role": "tool", "name": name, "content": text} for name, text in results]
        # One combined user turn: many templates require strict user/assistant alternation.
        body = "\n".join(f'<tool_response name="{name}">\n{text}\n</tool_response>' for name, text in results)
        return [{"role": "user", "content": body}]

    def parse_tool_calls(self, text: str, tools: list[dict]) -> tuple[list[ToolCall], list[str]]:
        """Returns (calls, errors). Errors are fed back to the model so it can fix its call."""
        calls, errors = [], []
        pos = 0
        while (i := text.find(self.start, pos)) != -1:
            j = text.find(self.end, i + len(self.start))
            # A missing end tag usually means the model hit EOS right after the JSON; try it anyway.
            raw = text[i + len(self.start): j if j != -1 else len(text)]
            pos = len(text) if j == -1 else j + len(self.end)
            try:
                parsed = self.parser(raw, tools) if self.parser else json.loads(raw.strip())
            except Exception as e:  # noqa: BLE001 - parsers raise a variety of errors
                errors.append(f"Could not parse tool call {raw.strip()[:300]!r}: {e}")
                continue
            for item in parsed if isinstance(parsed, list) else [parsed]:
                call = _normalize(item)
                if isinstance(call, str):
                    errors.append(call)
                else:
                    calls.append(call)
        if not calls and not errors:
            calls = _untagged_calls(text, {t["function"]["name"] for t in tools})
        return calls, errors


_FENCE = re.compile(r"```(?:json)?\s*([\[{].*?[\]}])\s*```", re.DOTALL)


def _untagged_calls(text: str, tool_names: set[str]) -> list[ToolCall]:
    """Small models sometimes skip the tool-call tags and emit the JSON bare or in a ```json
    fence. Accept that only when `name` is an exact tool name, so a JSON snippet inside a
    final answer is never mistaken for a call."""
    candidates = _FENCE.findall(text) or [text.strip()]
    calls = []
    for raw in candidates:
        try:
            item = json.loads(raw)
        except json.JSONDecodeError:
            continue
        # A list is a batch: several calls planned in one reply, run in order.
        for entry in item if isinstance(item, list) else [item]:
            call = _normalize(entry)
            if isinstance(call, ToolCall) and call.name in tool_names:
                calls.append(call)
    return calls


def _normalize(item: Any) -> ToolCall | str:
    if not isinstance(item, dict) or "name" not in item:
        return f"Tool call must be an object with 'name' and 'arguments', got: {str(item)[:300]}"
    args = item.get("arguments", item.get("parameters", {}))
    if isinstance(args, str):
        try:
            args = json.loads(args) if args.strip() else {}
        except json.JSONDecodeError as e:
            return f"Arguments for tool '{item['name']}' are not valid JSON: {e}"
    if not isinstance(args, dict):
        return f"Arguments for tool '{item['name']}' must be a JSON object"
    return ToolCall(item["name"], args)


class Backend(ABC):
    fmt: ChatFormat

    @abstractmethod
    def generate(self, messages: list[dict], tools: list[dict], on_text: OnText | None = None) -> Generation:
        ...

    @abstractmethod
    def count_tokens(self, messages: list[dict], tools: list[dict]) -> int:
        ...

    def parse_tool_calls(self, text: str, tools: list[dict]) -> tuple[list[ToolCall], list[str]]:
        return self.fmt.parse_tool_calls(text, tools)

    def tool_result_messages(self, results: list[tuple[str, str]]) -> list[dict]:
        return self.fmt.tool_result_messages(results)


def common_prefix_len(a: list[int], b: list[int]) -> int:
    n = min(len(a), len(b))
    for i in range(n):
        if a[i] != b[i]:
            return i
    return n
