#!/bin/bash
# Paste into claude.ai/code > Add cloud environment > Setup script.
# System-level only (runs before the repo is guaranteed to exist): JDK, Android SDK, emulator.
# The repo-level part (venv, system image, AVD, boot) is cloud/bootstrap.sh.
set -euo pipefail
SUDO=""; [ "$(id -u)" = 0 ] || SUDO="sudo"
export DEBIAN_FRONTEND=noninteractive
$SUDO apt-get update -qq
$SUDO apt-get install -y -qq openjdk-17-jdk-headless unzip zip curl python3-venv python3-pip \
  libpulse0 libgl1 libnss3 libxcomposite1 libxcursor1 libxi6 libxtst6 libasound2t64 2>/dev/null \
  || $SUDO apt-get install -y -qq openjdk-17-jdk-headless unzip zip curl python3-venv python3-pip libpulse0 libgl1 libnss3

SDK=/opt/android-sdk
if [ ! -x "$SDK/cmdline-tools/latest/bin/sdkmanager" ]; then
  $SUDO mkdir -p "$SDK/cmdline-tools" && $SUDO chown -R "$(id -u):$(id -g)" "$SDK"
  curl -fsSL -o /tmp/clt.zip https://dl.google.com/android/repository/commandlinetools-linux-11076708_latest.zip
  unzip -q /tmp/clt.zip -d "$SDK/cmdline-tools" && mv "$SDK/cmdline-tools/cmdline-tools" "$SDK/cmdline-tools/latest"
  rm /tmp/clt.zip
fi
yes | "$SDK/cmdline-tools/latest/bin/sdkmanager" --sdk_root="$SDK" --licenses >/dev/null || true
"$SDK/cmdline-tools/latest/bin/sdkmanager" --sdk_root="$SDK" \
  "platform-tools" "emulator" "build-tools;34.0.0" "platforms;android-34" >/dev/null

# On PATH without relying on the session's environment variables.
for t in platform-tools/adb emulator/emulator cmdline-tools/latest/bin/sdkmanager cmdline-tools/latest/bin/avdmanager; do
  $SUDO ln -sf "$SDK/$t" /usr/local/bin/"$(basename "$t")"
done
# Debug keystore for android/demo_app/build.sh.
mkdir -p ~/.android
[ -f ~/.android/debug.keystore ] || keytool -genkeypair -keystore ~/.android/debug.keystore -storepass android \
  -keypass android -alias androiddebugkey -keyalg RSA -validity 10000 -dname "CN=Android Debug,O=Android,C=US" >/dev/null 2>&1
echo "android sdk ready: $(adb version | head -1); kvm: $([ -e /dev/kvm ] && echo yes || echo NO, emulator will be very slow)"
