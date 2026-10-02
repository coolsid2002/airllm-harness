#!/usr/bin/env bash
# Serve the local vision model Artemis uses, on an OpenAI-compatible endpoint (localhost only).
#   android/start_vlm.sh            # foreground
#   android/start_vlm.sh --daemon   # background; log in runs/vlm.log, stop with: pkill -f mlx_vlm.server
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
REPO="$(cd "$HERE/../.." && pwd)"
PY="${VLM_PYTHON:-$REPO/.venv-vlm/bin/python}"
MODEL="${ARTEMIS_VLM_MODEL:-mlx-community/Qwen3-VL-8B-Instruct-4bit}"
PORT="${ARTEMIS_VLM_PORT:-8090}"

if curl -sf "http://127.0.0.1:$PORT/v1/models" >/dev/null 2>&1; then
  echo "vision server already running on 127.0.0.1:$PORT"
  exit 0
fi

ARGS=(-m mlx_vlm.server --host 127.0.0.1 --port "$PORT" --model "$MODEL" --max-tokens 2048)
if [[ "${1:-}" == "--daemon" ]]; then
  mkdir -p "$HERE/../runs"
  nohup "$PY" "${ARGS[@]}" >"$HERE/../runs/vlm.log" 2>&1 &
  echo "starting vision server (pid $!) on 127.0.0.1:$PORT; log: harness/runs/vlm.log"
  for _ in $(seq 1 120); do
    curl -sf "http://127.0.0.1:$PORT/v1/models" >/dev/null 2>&1 && { echo "ready"; exit 0; }
    sleep 2
  done
  echo "server did not come up in 4 minutes; see harness/runs/vlm.log" >&2
  exit 1
fi
exec "$PY" "${ARGS[@]}"
