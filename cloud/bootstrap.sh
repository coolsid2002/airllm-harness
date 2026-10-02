#!/bin/bash
# Run from the repo root at the start of a cloud session (after environment-setup.sh ran).
#   bash cloud/bootstrap.sh              harness venv + test deps (vendor/bugscout)
#   bash cloud/bootstrap.sh --artemis    + Artemis (vendor/artemis, own Python 3.12 venv via uv)
#   bash cloud/bootstrap.sh --airllm     + AirLLM (vendor/airllm, CPU torch; large download)
#   bash cloud/bootstrap.sh --device     + system image, AVD, headless emulator boot
#   bash cloud/bootstrap.sh --all        everything
# Safe to run twice.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"; cd "$ROOT"
export ANDROID_HOME=${ANDROID_HOME:-/opt/android-sdk} ANDROID_SDK_ROOT=${ANDROID_HOME:-/opt/android-sdk}
ARTEMIS=0 AIRLLM=0 DEVICE=0
for a in "$@"; do
  case "$a" in
    --artemis) ARTEMIS=1 ;; --airllm) AIRLLM=1 ;; --device) DEVICE=1 ;;
    --all) ARTEMIS=1 AIRLLM=1 DEVICE=1 ;;
    *) echo "unknown option $a"; exit 1 ;;
  esac
done

[ -d .venv ] || python3 -m venv .venv
.venv/bin/pip install -q -e vendor/bugscout -e ".[dev]" psutil
echo "harness ready: $(.venv/bin/python --version)"

if [ $AIRLLM = 1 ]; then
  .venv/bin/pip install -q torch --index-url https://download.pytorch.org/whl/cpu
  .venv/bin/pip install -q -e vendor/airllm
  echo "airllm ready (CPU only: fine for imports and small models, far too slow for 70B)"
fi

if [ $ARTEMIS = 1 ]; then
  command -v uv >/dev/null || python3 -m pip install -q --user uv || pip install -q uv
  export PATH="$HOME/.local/bin:$PATH"
  (cd vendor/artemis && uv sync -q --python 3.12)
  # Harness configs and scripts look for Artemis at ~/artemis (the Mac layout).
  [ -e "$HOME/artemis" ] || ln -s "$ROOT/vendor/artemis" "$HOME/artemis"
  # Point every Artemis model at one OpenAI-compatible vision endpoint. On the Mac that is the
  # local mlx-vlm server; in the cloud set ARTEMIS_VLM_URL / ARTEMIS_VLM_MODEL to a hosted one.
  .venv/bin/python android/make_artemis_config.py --artemis "$ROOT/vendor/artemis" \
    --model "${ARTEMIS_VLM_MODEL:-mlx-community/Qwen3-VL-8B-Instruct-4bit}" >/dev/null
  echo "artemis ready: vendor/artemis/.venv; vision endpoint ${ARTEMIS_VLM_URL:-http://127.0.0.1:8090/v1 (not running in the cloud)}"
fi

[ $DEVICE = 1 ] || exit 0

# ATD ("automated test device") images are made for headless CI: smaller and faster to boot.
# API 30+ because the harness uses `cmd connectivity airplane-mode`.
IMAGE=${IMAGE:-"system-images;android-34;aosp_atd;x86_64"}
[ "$(uname -m)" = x86_64 ] || { echo "emulator needs an x86_64 VM (this is $(uname -m))"; exit 2; }
sdkmanager --sdk_root="$ANDROID_HOME" "$IMAGE" >/dev/null
avdmanager list avd 2>/dev/null | grep -q "Name: harness" || \
  echo no | avdmanager create avd -n harness -k "$IMAGE" -d pixel_5 --force >/dev/null

if [ -e /dev/kvm ] && [ -r /dev/kvm ]; then ACCEL=on; BOOT_TIMEOUT=300; else ACCEL=off; BOOT_TIMEOUT=1500
  echo "no /dev/kvm: software emulation, boot can take 10-25 min and the device is ~10x slower"; fi
if ! adb devices | grep -q "^emulator-5554"; then
  nohup emulator -avd harness -no-window -no-audio -no-boot-anim -no-snapshot -gpu swiftshader_indirect \
    -accel $ACCEL -memory 3072 -cores "$(nproc | awk '{print ($1>4)?4:$1}')" -port 5554 > /tmp/emulator.log 2>&1 &
fi
adb wait-for-device
deadline=$((SECONDS + BOOT_TIMEOUT))
until [ "$(adb -s emulator-5554 shell getprop sys.boot_completed 2>/dev/null | tr -d '\r')" = 1 ]; do
  [ $SECONDS -lt $deadline ] || { echo "boot timed out; see /tmp/emulator.log"; exit 3; }
  sleep 10
done
for k in window_animation_scale transition_animation_scale animator_duration_scale; do
  adb -s emulator-5554 shell settings put global $k 0
done
adb -s emulator-5554 shell input keyevent 82 || true          # dismiss the lock screen
if [ $ARTEMIS = 1 ] && [ -f vendor/artemis/packages/artemis-accessibility-helper/ArtemisAccessibilityHelper.apk ]; then
  # Fast screen reads for droid.py; Artemis also installs it itself on first use.
  adb -s emulator-5554 install -r -g vendor/artemis/packages/artemis-accessibility-helper/ArtemisAccessibilityHelper.apk >/dev/null \
    && echo "artemis accessibility helper installed"
fi
echo "device ready: emulator-5554 ($(adb -s emulator-5554 shell getprop ro.build.version.release | tr -d '\r'))"
