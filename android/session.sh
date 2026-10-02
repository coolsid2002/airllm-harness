#!/usr/bin/env bash
# Start / stop everything an Android test session needs, tuned to keep the Mac cool and quiet.
#
#   android/session.sh start     # device (phone, or headless emulator) + quiet vision server
#   android/session.sh stop      # stop all of it, including stuck Artemis workers
#   android/session.sh status    # what is running and what it costs right now
#
# Knobs (env vars): AVD=Pixel6_arm  EMU_CORES=2  EMU_MEMORY=2048  VLM_DUTY=0.6  VLM_MAX_PIXELS=1000000
set -uo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
HARNESS="$(cd "$HERE/.." && pwd)"
REPO="$(cd "$HARNESS/.." && pwd)"
VLM_PY="${VLM_PYTHON:-$REPO/.venv-vlm/bin/python}"
PORT="${ARTEMIS_VLM_PORT:-8090}"
ANDROID_HOME="${ANDROID_HOME:-$HOME/Library/Android/sdk}"
AVD="${AVD:-Pixel6_arm}"
mkdir -p "$HARNESS/runs"

vlm_up() { curl -sf "http://127.0.0.1:$PORT/v1/models" >/dev/null 2>&1; }
devices() { adb devices 2>/dev/null | awk 'NR>1 && $2=="device" {print $1}'; }

low_power_note() {
  if [[ "$(pmset -g 2>/dev/null | awk '/lowpowermode/ {print $2}')" != "1" ]]; then
    echo "tip: Low Power Mode is off. It is the biggest single heat/fan reduction for local models:"
    echo "     sudo pmset -a lowpowermode 1      (undo: sudo pmset -a lowpowermode 0)"
  fi
}

start() {
  low_power_note
  if [[ -n "$(devices)" ]]; then
    echo "device: $(devices | tr '\n' ' ')(already connected)"
  else
    echo "device: none connected; booting emulator $AVD headless (${EMU_CORES:-2} cores, ${EMU_MEMORY:-2048} MB)"
    nohup "$ANDROID_HOME/emulator/emulator" -avd "$AVD" -no-window -no-audio -no-boot-anim \
      -cores "${EMU_CORES:-2}" -memory "${EMU_MEMORY:-2048}" -gpu host -no-snapshot-save \
      >"$HARNESS/runs/emulator.log" 2>&1 &
    adb wait-for-device
    for _ in $(seq 1 90); do
      [[ "$(adb shell getprop sys.boot_completed 2>/dev/null | tr -d '\r')" == "1" ]] && break
      sleep 2
    done
    # Animations cost GPU on every screen change and slow the agent's screen reads.
    for s in window_animation_scale transition_animation_scale animator_duration_scale; do
      adb shell settings put global "$s" 0 >/dev/null 2>&1
    done
    echo "device: $(devices | tr '\n' ' ')ready"
  fi

  local model
  model="$("$VLM_PY" "$HERE/vlm_server.py" --print-model-path 2>/dev/null | tail -1)"
  # Artemis must request exactly the served model name, or the server reloads 5 GB per request.
  "$REPO/.venv/bin/python" "$HERE/make_artemis_config.py" --model "$model" >/dev/null
  if vlm_up; then
    echo "vision server: already running on 127.0.0.1:$PORT"
  else
    nohup "$VLM_PY" "$HERE/vlm_server.py" >"$HARNESS/runs/vlm.log" 2>&1 &
    for _ in $(seq 1 120); do vlm_up && break; sleep 2; done
    vlm_up && echo "vision server: ready (duty ${VLM_DUTY:-0.6}, max ${VLM_MAX_PIXELS:-1000000} px)" \
           || { echo "vision server failed to start; see harness/runs/vlm.log" >&2; exit 1; }
  fi
}

stop() {
  pkill -f "testharness.cli .*run|bin/testharness .*run" 2>/dev/null && echo "stopped: harness runs"
  pkill -f "artemis\.main" 2>/dev/null && echo "stopped: Artemis task workers"
  pkill -f "vlm_server.py|mlx_vlm.server" 2>/dev/null && echo "stopped: vision server"
  for d in $(devices | grep '^emulator-'); do adb -s "$d" emu kill >/dev/null 2>&1 && echo "stopped: $d"; done
  sleep 1
  status
}

status() {
  echo "devices: $(devices | tr '\n' ' ')"
  vlm_up && echo "vision server: up on 127.0.0.1:$PORT" || echo "vision server: down"
  ps -Ao pid,pcpu,rss,command | grep -E "qemu-system|vlm_server|mlx_vlm.server|artemis\.main|testharness" \
    | grep -v grep | awk '{printf "  pid %-6s cpu %5s%%  mem %5d MB  ", $1, $2, $3/1024; for(i=4;i<=NF&&i<7;i++) printf "%s ", $i; print ""}'
  top -l 1 -n 0 | grep -E "CPU usage|PhysMem" | sed 's/^/  /'
}

case "${1:-status}" in
  start) start ;;
  stop) stop ;;
  status) status ;;
  *) echo "usage: $0 start|stop|status" >&2; exit 2 ;;
esac
