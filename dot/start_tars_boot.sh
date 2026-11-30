#!/bin/sh
# Rescue-proof TARS boot takeover. Waits for TECHO5 "healthy; slot committed" (tries reset to 0) BEFORE
# freeing audio from echod. If the marker never appears, exit WITHOUT touching hold (never risk rescue).
LOG=/data/techo5-linux/tars-boot.log
echo "$(date) start_tars_boot: waiting for TECHO5 healthy marker" >> "$LOG"
healthy=0
# Fast path: the on-disk try-counter already says the boot was committed healthy (persists across the boot).
if dd if=/dev/mmcblk0p8 bs=512 skip=14 count=1 2>/dev/null | tr -d '\000' | grep -q "TECHO5-TRIES 0 healthy"; then
  echo "$(date) already healthy (misc try-counter); taking over" >> "$LOG"; healthy=1
fi
i=0
while [ "$healthy" -ne 1 ] && [ $i -lt 90 ]; do
  if dmesg 2>/dev/null | grep -q "techo5-dot boot: healthy; slot committed"; then
    echo "$(date) healthy seen (dmesg); taking over audio" >> "$LOG"; healthy=1; break
  fi
  sleep 5; i=$((i+1))
done
if [ "$healthy" -ne 1 ]; then
  echo "$(date) NOT healthy after wait; leaving echod+watchdog untouched; exit" >> "$LOG"
  exit 1
fi
touch /run/techo5/hold
killall echod 2>/dev/null
sleep 1
echod tools led off >/dev/null 2>&1
mkdir -p /etc/dropbear
dropbear -R -p 22 2>/dev/null
echo "$(date) dropbear started (ssh :22)" >> "$LOG"
OP=/data/media/0/echo_dot_deploy/offline_pack
if [ -f /data/techo5-linux/tars_boot_greet.wav ]; then
  echod tools voice /data/techo5-linux/tars_boot_greet.wav >/dev/null 2>&1
else
  [ -f /tmp/ack_online.wav ] || sox "$OP/ack_online.wav" -r 16000 -c 1 -b 16 -e signed-integer /tmp/ack_online.wav 2>/dev/null
  [ -f /tmp/ack_online.wav ] && echod tools voice /tmp/ack_online.wav >/dev/null 2>&1
fi
sleep 2
mkdir -p /data/techo5-linux/pips
( while [ ! -e /run/techo5/tars_stop ]; do /data/techo5-linux/button-daemon-bin; sleep 2; done ) &
echo "$(date) button-daemon started" >> "$LOG"
echo "$(date) starting tars-loop (respawn supervisor)" >> "$LOG"
while :; do
  [ -e /run/techo5/tars_stop ] && { echo "$(date) tars_stop; exiting" >> "$LOG"; exit 0; }
  sh /data/techo5-linux/tars-loop.sh
  sleep 2
done
