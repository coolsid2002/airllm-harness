#!/usr/bin/env bash
# Build (and optionally install) the Harness Demo app without Gradle: aapt2 + javac + d8 + apksigner.
#   android/demo_app/build.sh            # builds build/harness-demo.apk
#   android/demo_app/build.sh --install  # also installs it on the connected device
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
SDK="${ANDROID_HOME:-$HOME/Library/Android/sdk}"
BT="$SDK/build-tools/$(ls "$SDK/build-tools" | sort -V | tail -1)"
PLATFORM="$SDK/platforms/$(ls "$SDK/platforms" | sort -V | tail -1)/android.jar"
JAVA_HOME="${JAVA_HOME:-/Applications/Android Studio.app/Contents/jbr/Contents/Home}"
OUT="$HERE/build"

rm -rf "$OUT" && mkdir -p "$OUT/classes"
"$BT/aapt2" link -o "$OUT/base.apk" -I "$PLATFORM" --manifest "$HERE/AndroidManifest.xml"
"$JAVA_HOME/bin/javac" -source 11 -target 11 -nowarn -classpath "$PLATFORM" -d "$OUT/classes" \
  $(find "$HERE/src" -name '*.java') 2>&1 | grep -v "^warning\|^Note\|bootstrap classpath" || true
"$BT/d8" --min-api 26 --lib "$PLATFORM" --output "$OUT" $(find "$OUT/classes" -name '*.class')
(cd "$OUT" && cp base.apk unsigned.apk && zip -q unsigned.apk classes.dex)
"$BT/zipalign" -f 4 "$OUT/unsigned.apk" "$OUT/aligned.apk"
"$BT/apksigner" sign --ks "$HOME/.android/debug.keystore" --ks-pass pass:android --key-pass pass:android \
  --ks-key-alias androiddebugkey --out "$OUT/harness-demo.apk" "$OUT/aligned.apk"
echo "built $OUT/harness-demo.apk"

if [[ "${1:-}" == "--install" ]]; then
  adb install -r -g "$OUT/harness-demo.apk"   # -g grants runtime permissions (notifications)
fi
