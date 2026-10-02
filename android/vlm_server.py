"""Quiet launcher for the local vision server Artemis uses (run it with .venv-vlm's Python).

Wraps mlx-vlm's own server with settings that cut GPU work and heat:

(mlx-vlm's prefix cache would help most, since Artemis resends the same long system prompt every
step, but mlx-vlm 0.7.4 doesn't support it for Qwen3-VL: "model has no make_cache".)
- Lower screenshot resolution: serves the model through a folder whose image preprocessor caps
  pixels (weights are symlinked, nothing is copied). Qwen3-VL answers in normalized coordinates,
  so taps still land in the right place.
- One request at a time, with a GPU duty-cycle limit: after a request that kept the GPU busy for
  N seconds, the next one waits N * (1/duty - 1) seconds (capped), so the chip gets idle time
  to shed heat instead of running flat out.
- Usage log: every request's tokens and GPU seconds go to runs/vlm_usage.jsonl for the
  `testharness dashboard` cost report.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
INFERENCE_PATHS = ("/v1/chat/completions", "/chat/completions", "/v1/completions", "/v1/responses", "/responses")


def lowres_model_dir(model_id: str, max_pixels: int) -> str:
    """A folder that looks like the model but caps the image preprocessor's pixel budget."""
    from huggingface_hub import snapshot_download

    src = Path(snapshot_download(model_id))
    dst = HERE / "models" / f"{model_id.replace('/', '--')}-maxpx{max_pixels}"
    dst.mkdir(parents=True, exist_ok=True)
    for f in src.iterdir():
        link = dst / f.name
        if f.name == "preprocessor_config.json":
            cfg = json.loads(f.read_text())
            cfg["size"] = {**cfg.get("size", {}), "longest_edge": max_pixels}
            cfg["max_pixels"] = max_pixels
            link.write_text(json.dumps(cfg, indent=2))
        elif not link.exists():
            link.symlink_to(f.resolve())
    return str(dst)


class _TokenLogTap(logging.Handler):
    """Reads mlx-vlm's own per-request log lines. Streamed responses (which is how Artemis calls
    the server) carry no usage block, but the server always logs prefill and decode counts."""

    PREFILL = re.compile(r"Prefill completed: .*?prompt_tokens=(\d+) cached_tokens=(\d+)")
    DECODE = re.compile(r"Decode completed: .*?generated_tokens=(\d+)")

    def __init__(self):
        super().__init__(level=logging.INFO)
        self.last: dict[str, int] = {}

    def emit(self, record: logging.LogRecord) -> None:
        msg = record.getMessage()
        if m := self.PREFILL.search(msg):
            self.last["prompt_tokens"], self.last["cached_tokens"] = int(m.group(1)), int(m.group(2))
        elif m := self.DECODE.search(msg):
            self.last["completion_tokens"] = int(m.group(1))


class QuietMiddleware:
    """ASGI middleware: serialize inference, enforce GPU cooldown, log usage."""

    def __init__(self, app, duty: float, max_cooldown: float, log_path: Path):
        self.tap = _TokenLogTap()
        logging.getLogger().addHandler(self.tap)
        self.app = app
        self.duty = duty
        self.max_cooldown = max_cooldown
        self.log_path = log_path
        self.lock = asyncio.Lock()
        self.next_allowed = 0.0

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["path"] not in INFERENCE_PATHS:
            return await self.app(scope, receive, send)

        request_body = bytearray()

        async def recv():
            message = await receive()
            if message["type"] == "http.request" and len(request_body) < 64_000_000:
                request_body.extend(message.get("body", b""))
            return message

        response_tail = bytearray()

        async def snd(message):
            if message["type"] == "http.response.body":
                response_tail.extend(message.get("body", b""))
                del response_tail[:-200_000]  # usage is at the end; keep memory bounded
            await send(message)

        queued = time.time()
        async with self.lock:
            cooldown = max(0.0, min(self.next_allowed - time.monotonic(), self.max_cooldown))
            if cooldown:
                await asyncio.sleep(cooldown)
            start = time.monotonic()
            self.tap.last = {}  # requests are serialized, so log lines from now on are this request's
            try:
                await self.app(scope, recv, snd)
            finally:
                busy = time.monotonic() - start
                if self.duty < 1:
                    self.next_allowed = time.monotonic() + busy * (1 / self.duty - 1)
                self._log(queued, busy, cooldown, request_body, response_tail)

    def _log(self, queued, busy, cooldown, request_body: bytearray, response_tail: bytearray) -> None:
        tail = response_tail.decode("utf-8", "replace")

        def last_int(key: str) -> int | None:
            found = re.findall(rf'"{key}"\s*:\s*(\d+)', tail)
            return int(found[-1]) if found else None

        model = re.search(rb'"model"\s*:\s*"([^"]+)"', bytes(request_body[:4096]))
        logged = self.tap.last
        record = {
            "t": round(queued, 3),
            "gpu_seconds": round(busy, 3),
            "cooldown_seconds": round(cooldown, 3),
            "prompt_tokens": last_int("prompt_tokens") or logged.get("prompt_tokens"),
            "completion_tokens": last_int("completion_tokens") or logged.get("completion_tokens"),
            "cached_tokens": last_int("cached_tokens") if last_int("cached_tokens") is not None else logged.get("cached_tokens"),
            "images": len(re.findall(rb'"image_url"\s*:', bytes(request_body))),
            "model": model.group(1).decode() if model else None,
        }
        with self.log_path.open("a") as f:
            f.write(json.dumps(record) + "\n")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--model", default=os.environ.get("ARTEMIS_VLM_MODEL", "mlx-community/Qwen3-VL-8B-Instruct-4bit"))
    ap.add_argument("--port", type=int, default=int(os.environ.get("ARTEMIS_VLM_PORT", 8090)))
    ap.add_argument("--max-pixels", type=int, default=int(os.environ.get("VLM_MAX_PIXELS", 1_000_000)),
                    help="screenshot pixel budget (default 1M, ~1000 image tokens; 0 = full resolution)")
    ap.add_argument("--duty", type=float, default=float(os.environ.get("VLM_DUTY", 0.6)),
                    help="max fraction of time the GPU may be busy (1 = no cooldown)")
    ap.add_argument("--max-cooldown", type=float, default=15.0,
                    help="cap on one cooldown wait; keeps requests under Artemis' 60s timeout")
    ap.add_argument("--print-model-path", action="store_true", help="print the served model name and exit")
    args = ap.parse_args()

    served = lowres_model_dir(args.model, args.max_pixels) if args.max_pixels > 0 else args.model
    if args.print_model_path:
        print(served)
        return

    runs = HERE.parent / "runs"
    runs.mkdir(exist_ok=True)
    import mlx_vlm.server as server
    from mlx_vlm.server import cli

    server.app.add_middleware(QuietMiddleware, duty=args.duty, max_cooldown=args.max_cooldown,
                              log_path=runs / "vlm_usage.jsonl")
    sys.argv = [sys.argv[0], "--host", "127.0.0.1", "--port", str(args.port), "--model", served,
                "--max-tokens", "2048", "--max-num-seqs", "1", "--log-progress-interval", "0"]
    print(f"quiet vision server: model={served} duty={args.duty} max_pixels={args.max_pixels}", flush=True)
    cli.main()


if __name__ == "__main__":
    main()
