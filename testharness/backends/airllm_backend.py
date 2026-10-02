"""AirLLM backend: streams one layer at a time from disk, so it can run models far larger than RAM.

That is also why it is slow: every generated token re-reads every layer. Use it when the model
you need doesn't fit in memory; otherwise prefer the mlx backend. On macOS AirLLM only supports
Llama-architecture models and greedy decoding (temperature is ignored).
"""

from __future__ import annotations

import os
import time

from ..config import ModelConfig
from .base import Backend, ChatFormat, Generation, OnText


class AirLLMBackend(Backend):
    def __init__(self, cfg: ModelConfig):
        os.environ.setdefault("TQDM_DISABLE", "1")  # AirLLM prints a progress bar per token otherwise
        import mlx.core as mx
        from airllm import AutoModel

        self.cfg = cfg
        self._mx = mx
        self.model = AutoModel.from_pretrained(cfg.id, hf_token=cfg.hf_token)
        if not hasattr(self.model, "model_generate"):
            raise RuntimeError("the AirLLM backend currently supports the macOS (MLX) model class only")
        self.tokenizer = self.model.tokenizer
        self.fmt = ChatFormat(self.tokenizer, native=False)
        eos = self.tokenizer.eos_token_id
        self.eos_ids = set(eos if isinstance(eos, list) else [eos])

    def _encode(self, messages: list[dict], tools: list[dict]) -> list[int]:
        return self.tokenizer.encode(self.fmt.render(messages, tools), add_special_tokens=False)

    def count_tokens(self, messages: list[dict], tools: list[dict]) -> int:
        return len(self._encode(messages, tools))

    def generate(self, messages: list[dict], tools: list[dict], on_text: OnText | None = None) -> Generation:
        tokens = self._encode(messages, tools)
        start = time.time()
        out: list[int] = []
        text = ""
        gen = self.model.model_generate(self._mx.array([tokens]))
        for y in gen:
            token = y.item()
            if token in self.eos_ids:
                break
            out.append(token)
            new_text = self.tokenizer.decode(out, skip_special_tokens=True)
            if on_text and len(new_text) > len(text):
                on_text(new_text[len(text):])
            text = new_text
            # No point paying minutes per token after the tool call is complete.
            if len(out) >= self.cfg.max_new_tokens or self.fmt.end in text:
                break
        gen.close()
        return Generation(text, len(tokens), len(tokens), len(out), time.time() - start)
