#!/bin/bash
# Run from the repo root at the start of a cloud session (after environment-setup.sh ran):
#   bash cloud/bootstrap.sh            # venv + tests' deps only
#   bash cloud/bootstrap.sh --device   # also download the system image, create the AVD, boot it
# Prints the emulator serial when it is ready. Safe to run twice.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"; cd "$ROOT"
export ANDROID_HOME=${ANDROID_HOME:-/opt/android-sdk} ANDROID_SDK_ROOT=${ANDROID_HOME:-/opt/android-sdk}

[ -d .venv ] || python3 -m venv .venv
.venv/bin/pip install -q -e vendor/bugscout -e ".[dev]" psutil
echo "python ready: $(.venv/bin/python --version)"
[ "${1:-}" = "--device" ] || exit 0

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
echo "device ready: emulator-5554 ($(adb -s emulator-5554 shell getprop ro.build.version.release | tr -d '\r'))"
