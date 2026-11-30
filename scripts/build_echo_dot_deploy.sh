#!/usr/bin/env bash
# Build the static ARMv7 Echo Dot satellite and assemble the deploy bundle.
# The Arch host only needs Docker; no Go or Android/ARM toolchains are installed.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

DIST="$ROOT/dist"
BUNDLE="$DIST/echo_dot_deploy"
GO_IMAGE="${GO_IMAGE:-golang:1.23-alpine}"

mkdir -p "$DIST"

echo "==> cross-compiling static linux/armv7 satellite in $GO_IMAGE"
docker run --rm \
  -v "$ROOT":/src \
  -w /src \
  -e GOOS=linux \
  -e GOARCH=arm \
  -e GOARM=7 \
  -e CGO_ENABLED=0 \
  "$GO_IMAGE" \
  go build -ldflags="-s -w" -o dist/tars-satellite ./satellite

echo "==> binary"
ls -lh "$DIST/tars-satellite"
file "$DIST/tars-satellite" || true

rm -rf "$BUNDLE"
mkdir -p "$BUNDLE/offline_pack"

cp "$DIST/tars-satellite" "$BUNDLE/tars-satellite"
cp "$ROOT/satellite/start_tars.sh" "$BUNDLE/start_tars.sh"
chmod 755 "$BUNDLE/tars-satellite" "$BUNDLE/start_tars.sh"

if [[ -d "$ROOT/voice/offline_pack" ]]; then
  cp -a "$ROOT"/voice/offline_pack/. "$BUNDLE/offline_pack/"
else
  echo "WARNING: voice/offline_pack missing; run scripts/build_offline_pack.py first" >&2
fi

cat > "$BUNDLE/README.txt" <<'EOF'
TARS Echo Dot 2nd Gen deploy bundle (RS03QR / biscuit)

From Windows (ADB, one push):
  adb push echo_dot_deploy /sdcard/
  adb shell sh /sdcard/echo_dot_deploy/start_tars.sh

If /sdcard/echo_dot_deploy already exists and ADB nests the folder, use:
  adb push echo_dot_deploy/. /sdcard/echo_dot_deploy/

The launcher copies the static binary to /data/local/tmp, stops Amazon's
local Alexa services (best effort), and starts tars-satellite in the background.

Log:    /sdcard/tars_satellite.log
PID:    /sdcard/tars_satellite.pid

Useful overrides (environment variables before start_tars.sh):
  TARS_SERVER=http://192.168.7.50:8000
  TARS_SPEAKER=Admin
  TARS_CAP_DEV=1
  TARS_PLAY_DEV=0
  TARS_WAKE_WORD="hey tars"
  TARS_VERBOSE=1

Manual diagnostics:
  adb shell /data/local/tmp/tars-satellite --test-mic
  adb shell /data/local/tmp/tars-satellite --scan-buttons
  adb shell /data/local/tmp/tars-satellite --server http://192.168.7.50:8000 --offline-dir /sdcard/tars_deploy/offline_pack --continuous

Hardware notes:
  - Native 32-bit armeabi-v7a static ELF, no Android Java framework.
  - Mic/playback use tinycap/tinyplay from /system/bin.
  - LEDs write /sys/devices/soc/11007000.i2c/i2c-0/0-003f/frame.
  - Action button and Mute button are read from /dev/input/event*.
  - If the LED sysfs format differs, the binary falls back to
    /system/etc/led-resources/*.animation and then log-only.
EOF

(
  cd "$BUNDLE"
  find . -type f -maxdepth 2 -printf '%p\t%s bytes\n' | sort
)

echo
echo "==> deploy bundle: $BUNDLE"
echo "Push it with: adb push \"$BUNDLE\" /sdcard/"
echo "Then run: adb shell sh /sdcard/echo_dot_deploy/start_tars.sh"
