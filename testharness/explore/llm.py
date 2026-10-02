"""bugscout's `llm.call_tool` interface, answered by local models instead of a cloud API.

Text prompts (which action to try next) go to the local coder model through mlx. Prompts with a
screenshot (the visual oracle) go to the local vision server that Artemis also uses. Both are
asked for a JSON object matching the tool's schema; bugscout falls back to its heuristic whenever
an answer is unusable, so a weak answer costs nothing but a heuristic choice.
"""

from __future__ import annotations

import base64
import json
import re
import urllib.request

from bugscout.llm import Usage

_JSON = re.compile(r"\{.*\}", re.DOTALL)


def _instructions(tool: dict) -> str:
    props = tool["input_schema"].get("properties", {})
    fields = ", ".join(f'"{k}" ({v.get("type", "any")}: {v.get("description", "")})' for k, v in props.items())
    return (f"\n\nAnswer with ONLY one JSON object for `{tool['name']}` and nothing else. "
            f"Fields: {fields}. Required: {', '.join(tool['input_schema'].get('required', []))}.")


def _parse(text: str) -> dict:
    m = _JSON.search(text or "")
    if not m:
        return {}
    try:
        value = json.loads(m.group(0))
    except json.JSONDecodeError:
        return {}
    return value if isinstance(value, dict) else {}


class LocalLLM:
    def __init__(self, text_model: str = "mlx-community/Qwen2.5-Coder-7B-Instruct-4bit",
                 vision_url: str = "http://127.0.0.1:8090/v1"):
        self.text_model_id = text_model
        self.vision_url = vision_url.rstrip("/")
        self.usage = Usage()
        self._model = self._tokenizer = None
        self._vision_model: str | None = None

    # -- text: the action picker ---------------------------------------------------------
    def _load_text(self):
        if self._model is None:
            from mlx_lm import load
            self._model, self._tokenizer = load(self.text_model_id)
        return self._model, self._tokenizer

    def _text(self, system: str, prompt: str, max_tokens: int) -> str:
        from mlx_lm import generate
        from mlx_lm.sample_utils import make_sampler
        model, tok = self._load_text()
        chat = tok.apply_chat_template([{"role": "system", "content": system}, {"role": "user", "content": prompt}],
                                       add_generation_prompt=True, tokenize=False)
        out = generate(model, tok, chat, max_tokens=max_tokens, sampler=make_sampler(temp=0.0), verbose=False)
        self.usage.add(self.text_model_id, len(tok.encode(chat)), len(tok.encode(out)))
        return out

    # -- vision: the visual oracle -------------------------------------------------------
    def _served_vision_model(self) -> str:
        if self._vision_model is None:
            with urllib.request.urlopen(f"{self.vision_url}/models", timeout=10) as r:
                models = json.load(r).get("data", [])
            loaded = [m["id"] for m in models if m.get("loaded")]
            if not loaded:
                raise RuntimeError("the local vision server has no model loaded (android/session.sh start)")
            self._vision_model = loaded[0]
        return self._vision_model

    def _vision(self, system: str, prompt: str, image: bytes, image_type: str, max_tokens: int) -> str:
        url = f"data:{image_type};base64," + base64.b64encode(image).decode("ascii")
        body = {"model": self._served_vision_model(), "temperature": 0, "max_tokens": max_tokens, "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": [{"type": "text", "text": prompt}, {"type": "image_url", "image_url": {"url": url}}]}]}
        req = urllib.request.Request(f"{self.vision_url}/chat/completions", data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=180) as r:
            data = json.load(r)
        usage = data.get("usage") or {}
        self.usage.add("local-vision", usage.get("prompt_tokens") or 0, usage.get("completion_tokens") or 0)
        return data["choices"][0]["message"]["content"]

    # -- bugscout interface --------------------------------------------------------------
    def call_tool(self, model: str, system: str, text: str, tool: dict, image: bytes | None = None,
                  image_type: str = "image/jpeg", max_tokens: int = 1024) -> dict:
        prompt = text + _instructions(tool)
        if image:
            answer = self._vision(system, prompt, image, image_type, max_tokens)
        else:
            answer = self._text(system, prompt, min(max_tokens, 300))
        return _parse(answer)
