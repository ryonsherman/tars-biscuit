#!/system/bin/sh
# TARS satellite launcher for a rooted Echo Dot 2nd Gen (RS03QR / biscuit).
# Best-effort: stop Amazon's local Alexa stack, copy the static ARM binary to
# /data/local/tmp (avoids /sdcard noexec), then start it in the background.

set -u

BASE="$(cd "$(dirname "$0")" 2>/dev/null && pwd)"
BASE="${BASE:-/sdcard/echo_dot_deploy}"
BIN=/data/local/tmp/tars-satellite
OFFLINE="${TARS_OFFLINE_DIR:-/sdcard/tars_offline}"
if [ ! -d "$OFFLINE" ]; then
  OFFLINE="$BASE/offline_pack"
fi
LOG=/sdcard/tars_satellite.log
PIDFILE=/sdcard/tars_satellite.pid

SERVER="${TARS_SERVER:-http://192.168.7.50:8000}"
SPEAKER="${TARS_SPEAKER:-Admin}"
CAPDEV="${TARS_CAP_DEV:-1}"
PLAYDEV="${TARS_PLAY_DEV:-0}"
LEDDEV="${TARS_LED_DEV:-/sys/devices/soc/11007000.i2c/i2c-0/0-003f/frame}"
WAKE="${TARS_WAKE_WORD:-hey tars}"

echo "TARS satellite deploy: $BASE"
echo "server=$SERVER speaker=$SPEAKER cap=$CAPDEV play=$PLAYDEV"

# Stop Amazon's local voice stack. These names vary by firmware; every command
# is best-effort and must not abort the launch.
for svc in alexa avs tcomm state_sync device_control marketplace; do
  stop "$svc" >/dev/null 2>&1 || true
done
for pkg in com.amazon.avs com.amazon.alexa com.amazon.tcomm com.amazon.device.control; do
  am force-stop "$pkg" >/dev/null 2>&1 || true
done
for proc in alexa avs tcomm com.amazon.avs com.amazon.alexa; do
  killall -TERM "$proc" >/dev/null 2>&1 || true
done

# Stop a previous TARS satellite.
if [ -f "$PIDFILE" ]; then
  OLD="$(cat "$PIDFILE" 2>/dev/null || true)"
  if [ -n "$OLD" ]; then
    kill -TERM "$OLD" >/dev/null 2>&1 || true
  fi
fi
pkill -f tars-satellite >/dev/null 2>&1 || true

if [ ! -f "$BASE/tars-satellite" ]; then
  echo "ERROR: missing $BASE/tars-satellite" >&2
  exit 1
fi

cp "$BASE/tars-satellite" "$BIN" || exit 1
chmod 755 "$BIN"

if [ ! -d "$OFFLINE" ]; then
  echo "WARNING: offline pack missing at $OFFLINE" >&2
fi

set -- --server "$SERVER" --offline-dir "$OFFLINE" --speaker "$SPEAKER" \
      --cap-dev "$CAPDEV" --play-dev "$PLAYDEV" --led-dev "$LEDDEV" \
      --continuous --wake-word "$WAKE"
if [ "${TARS_VERBOSE:-0}" = "1" ]; then
  set -- "$@" --verbose
fi

: > "$LOG"
if command -v nohup >/dev/null 2>&1; then
  nohup "$BIN" "$@" >>"$LOG" 2>&1 &
else
  "$BIN" "$@" >>"$LOG" 2>&1 &
fi
PID=$!
echo "$PID" > "$PIDFILE"
sleep 1

echo "started pid=$PID"
echo "log: $LOG"
tail -n 20 "$LOG" 2>/dev/null || true
