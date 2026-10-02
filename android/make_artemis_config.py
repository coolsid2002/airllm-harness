"""Generate an Artemis config that runs every model call against a local OpenAI-compatible server.

Artemis reads `ARTEMIS_ARTEMIS_JSONC` before its own config files, so this leaves the Artemis
checkout untouched. Re-run after updating Artemis to pick up new factory defaults:

    python android/make_artemis_config.py --artemis ~/artemis --model mlx-community/Qwen3-VL-8B-Instruct-4bit
"""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

# Every LLM slot Artemis knows about. The loader drops slots it doesn't list when the config uses
# the short "default"+"nodes" form, and two of them then silently fall back to Gemini, so the
# fully expanded form (which the loader passes through as-is) is written instead.
AGENT_NODES = [
    "planner", "summarizer", "operator", "operator_summarizer", "log_reader_sub_agent", "log_analyzer",
    "diagnoser", "checker", "planner_avatar", "history_analyzer_expert", "diagnoser_expert", "explorer",
    "history_analyzer", "validator_pixel_safety_net", "planner_validation", "output_analyzer",
]
UTILS_NODES = ["outputter", "hopper", "video_analyzer", "object_detector"]


def load_jsonc(text: str) -> dict:
    """Strip // and /* */ comments (outside strings) and trailing commas, then parse."""
    out, i, n, in_str = [], 0, len(text), False
    while i < n:
        c = text[i]
        if in_str:
            out.append(c)
            if c == "\\":
                out.append(text[i + 1])
                i += 1
            elif c == '"':
                in_str = False
        elif c == '"':
            in_str = True
            out.append(c)
        elif text.startswith("//", i):
            i = text.find("\n", i)
            i = n if i == -1 else i
            continue
        elif text.startswith("/*", i):
            i = text.index("*/", i) + 2
            continue
        else:
            out.append(c)
        i += 1
    return json.loads(re.sub(r",(\s*[}\]])", r"\1", "".join(out)))


def build(factory: dict, model: str) -> dict:
    local = {"provider": "custom", "model": model, "temperature": 0.0}
    slot = {**local, "fallback": dict(local)}

    cfg = {k: v for k, v in factory.items() if k not in ("default", "presets", "nodes")}
    cfg.update({node: dict(slot) for node in AGENT_NODES})
    cfg["utils"] = {node: dict(slot) for node in UTILS_NODES}

    agent = cfg.setdefault("agent", {})
    flash = agent.setdefault("flash", {})
    # The Flash step summarizer builds a Gemini client directly for any model name, and its
    # "use the config" path (empty name) looks the slot up in the wrong table and falls back to
    # Gemini too. Off is the only local-only setting; Flash then keeps raw step history.
    flash.setdefault("step_summarizer", {}).update(enabled=False, model=model)
    # Screen-recording analysis needs a video model; the local VLM only takes still images.
    agent.setdefault("pro", {}).setdefault("video_analyzer", {})["enabled"] = False
    agent.setdefault("video_analyzer", {})["enabled"] = False
    # The layered transcript's chunk compressor always calls Gemini. The legacy path it falls back
    # to sends only the current turn's state, which also keeps prompts small for a local model.
    memory = agent.setdefault("memory", {})
    memory.setdefault("transcript", {})["enabled"] = False
    chunking = memory.get("chunking")
    if isinstance(chunking, dict):
        chunking["model"] = model
    return cfg


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--artemis", default=str(Path.home() / "artemis"), help="Artemis checkout")
    ap.add_argument("--model", default="mlx-community/Qwen3-VL-8B-Instruct-4bit")
    ap.add_argument("--out", default=str(Path(__file__).with_name("artemis.local.json")))
    args = ap.parse_args()

    factory_path = Path(args.artemis).expanduser() / "artemis" / "resources" / "config" / "artemis.jsonc"
    cfg = build(load_jsonc(factory_path.read_text()), args.model)
    Path(args.out).write_text(json.dumps(cfg, indent=2) + "\n")
    print(f"wrote {args.out} (from {factory_path}, model {args.model})")


if __name__ == "__main__":
    main()
