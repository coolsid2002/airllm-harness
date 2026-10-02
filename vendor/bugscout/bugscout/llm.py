"""LLM access. One method, `call_tool`, which forces a structured answer.

The SDK is imported lazily so the free heuristic mode runs without it.
Swap this class out to use another provider; nothing else imports `anthropic`.
"""
from __future__ import annotations

import base64
from dataclasses import dataclass, field


@dataclass
class Usage:
    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    by_model: dict = field(default_factory=dict)

    def add(self, model: str, inp: int, out: int) -> None:
        self.calls += 1
        self.input_tokens += inp
        self.output_tokens += out
        m = self.by_model.setdefault(model, {"calls": 0, "input_tokens": 0, "output_tokens": 0})
        m["calls"] += 1
        m["input_tokens"] += inp
        m["output_tokens"] += out

    def cost(self, prices_per_mtok: dict) -> float | None:
        """USD, if the operator configured prices for every model used."""
        if not self.by_model or not all(m in prices_per_mtok for m in self.by_model):
            return None
        total = 0.0
        for model, u in self.by_model.items():
            p_in, p_out = prices_per_mtok[model]
            total += u["input_tokens"] / 1e6 * p_in + u["output_tokens"] / 1e6 * p_out
        return total


class AnthropicLLM:
    def __init__(self, api_key: str | None = None, base_url: str | None = None):
        try:
            import anthropic
        except ImportError as exc:
            raise RuntimeError(
                "The LLM policy needs the Anthropic SDK: pip install anthropic "
                "(and set ANTHROPIC_API_KEY). Or run with --policy heuristic."
            ) from exc
        kwargs = {k: v for k, v in {"api_key": api_key, "base_url": base_url}.items() if v}
        self._client = anthropic.Anthropic(**kwargs)   # reads ANTHROPIC_API_KEY by default
        self.usage = Usage()

    def call_tool(self, model: str, system: str, text: str, tool: dict,
                  image: bytes | None = None, image_type: str = "image/jpeg",
                  max_tokens: int = 1024) -> dict:
        """Ask the model and force it to answer by calling `tool`. Returns the tool input."""
        content: list[dict] = []
        if image:
            content.append({
                "type": "image",
                "source": {"type": "base64", "media_type": image_type,
                           "data": base64.standard_b64encode(image).decode("ascii")},
            })
        content.append({"type": "text", "text": text})
        response = self._client.messages.create(
            model=model,
            max_tokens=max_tokens,
            system=system,
            tools=[tool],
            tool_choice={"type": "tool", "name": tool["name"]},
            messages=[{"role": "user", "content": content}],
        )
        self.usage.add(model, response.usage.input_tokens, response.usage.output_tokens)
        for block in response.content:
            if getattr(block, "type", "") == "tool_use":
                return dict(block.input)
        return {}
