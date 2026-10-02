"""mlx-lm backend: the whole model stays in unified memory, so steps take seconds, not minutes.

Agent conversations only ever grow at the end, so the KV cache from the previous step is kept
and only the new suffix (tool results + the next prompt header) is run through the model.
"""

from __future__ import annotations

import time

from mlx_lm import load, stream_generate
from mlx_lm.models.cache import can_trim_prompt_cache, make_prompt_cache, trim_prompt_cache
from mlx_lm.sample_utils import make_sampler

from ..config import ModelConfig
from .base import Backend, ChatFormat, Generation, OnText, common_prefix_len


class MlxBackend(Backend):
    def __init__(self, cfg: ModelConfig):
        self.cfg = cfg
        self.model, self.tokenizer = load(cfg.id)
        self.fmt = ChatFormat(
            self.tokenizer._tokenizer,
            native=self.tokenizer.has_tool_calling,
            start=self.tokenizer.tool_call_start,
            end=self.tokenizer.tool_call_end,
            parser=self.tokenizer.tool_parser,
        )
        self.sampler = make_sampler(temp=cfg.temperature)
        self._cache = make_prompt_cache(self.model)
        self._cached: list[int] = []  # tokens whose keys/values are in self._cache

    def _encode(self, messages: list[dict], tools: list[dict]) -> list[int]:
        return self.tokenizer.encode(self.fmt.render(messages, tools), add_special_tokens=False)

    def count_tokens(self, messages: list[dict], tools: list[dict]) -> int:
        return len(self._encode(messages, tools))

    def _reuse_cache(self, tokens: list[int]) -> int:
        """Trim the cache to the longest prefix shared with `tokens`; return its length."""
        keep = common_prefix_len(self._cached, tokens)
        keep = min(keep, len(tokens) - 1)  # at least one token must be fed to get logits
        if keep < len(self._cached):
            if can_trim_prompt_cache(self._cache):
                trim_prompt_cache(self._cache, len(self._cached) - keep)
            else:
                self._cache, keep = make_prompt_cache(self.model), 0
        self._cached = tokens[:keep]
        return keep

    def generate(self, messages: list[dict], tools: list[dict], on_text: OnText | None = None) -> Generation:
        tokens = self._encode(messages, tools)
        keep = self._reuse_cache(tokens)
        start = time.time()
        text, generated = [], []
        for resp in stream_generate(self.model, self.tokenizer, tokens[keep:], max_tokens=self.cfg.max_new_tokens,
                                    sampler=self.sampler, prompt_cache=self._cache):
            if resp.finish_reason != "stop":  # on "stop", resp.token is the EOS, which isn't in the text
                generated.append(resp.token)
            text.append(resp.text)
            if on_text and resp.text:
                on_text(resp.text)
        self._sync_cache(tokens + generated)
        return Generation("".join(text), len(tokens) - keep, len(tokens), len(generated), time.time() - start)

    def _sync_cache(self, seen: list[int]) -> None:
        """Record exactly which tokens the cache now holds, so the next prefix match is valid."""
        offset = getattr(self._cache[0], "offset", None)
        if offset is None:  # cache type without an offset: don't trust it for reuse
            self._cache, self._cached = make_prompt_cache(self.model), []
            return
        if offset > len(seen):  # holds a token we never saw (e.g. the EOS); drop it
            if not can_trim_prompt_cache(self._cache):
                self._cache, self._cached = make_prompt_cache(self.model), []
                return
            trim_prompt_cache(self._cache, offset - len(seen))
            offset = len(seen)
        self._cached = seen[:offset]
