#!/bin/sh
# TARS loop v7: speech-band gate, mute-safe direct-frame LED, led_override held through action turns,
# no duplicate ack on button-wake, notifications gated behind /data/techo5-linux/notifications.enabled.
trap 'rm -f /run/techo5/tars_playing.lock' EXIT INT TERM
SRV=http://192.168.7.50:8000
R=/tmp/ti.raw; W=/tmp/ti.wav; Q=/tmp/tr.wav; O=/tmp/to.wav
log=/data/techo5-linux/tars-loop.log
OP=/data/media/0/echo_dot_deploy/offline_pack
GATE=0.022
FRAME=/sys/bus/i2c/devices/0-003f/frame
OVR=/run/techo5/led_override
led(){
  [ -e /run/techo5/led_override ] && return 0
  [ -e /run/techo5/tars_muted ] && return 0
  case "$1" in
    off) printf '000000000000000000000000000000000000000000000000000000000000000000000000' > "$FRAME" ;;
    all) z=""; i=0; while [ $i -lt 12 ]; do z="$z$2"; i=$((i+1)); done; printf "$z" > "$FRAME" ;;
  esac
}
endfw(){ rm -f "$OVR"; led off; }
say(){ echo "$(date) tars: $*" >> "$log"; }
for s in ack_listening ack_working err_offline; do
  [ -f "/tmp/$s.wav" ] || sox "$OP/$s.wav" -r 16000 -c 1 -b 16 -e signed-integer "/tmp/$s.wav" 2>/dev/null
done
idle=0
say "loop start v7 (gate=$GATE, led_override-safe)"
while :; do
  [ -e /run/techo5/tars_stop ] && { say "tars_stop flag"; exit 0; }
  if [ -e /run/techo5/tars_muted ]; then sleep 1; continue; fi
  led off
  SECS=3.5; fw=0
  if [ -e /run/techo5/force_wake ]; then rm -f /run/techo5/force_wake; SECS=4.5; fw=1; fi
  echod tools mic -t "$SECS" --raw "$R" >/dev/null 2>&1
  sox -t raw -e signed-integer -b 24 -c 9 -r 16000 "$R" -c 1 -b 16 -e signed-integer "$W" 2>/dev/null
  rm -f /run/techo5/tars_listening
  [ -s "$W" ] || { sleep 0.3; [ "$fw" = 1 ] && endfw; continue; }
  RMS=$(sox "$W" -n sinc 300-3400 stat 2>&1 | awk '/RMS .*amplitude/{print $3}')
  if awk -v r="$RMS" "BEGIN{exit (r+0 < $GATE)?0:1}"; then
    idle=$((idle+1))
    if [ -e /data/techo5-linux/notifications.enabled ] && [ $((idle % 3)) -eq 0 ]; then
      A=$(curl -s --max-time 3 "$SRV/poll" | grep -o '"has_alert":true')
      if [ -n "$A" ] && [ ! -e /run/techo5/tars_muted ] && [ ! -e /run/techo5/led_override ]; then
        touch /run/techo5/has_alert; led all ff8800
      else
        rm -f /run/techo5/has_alert
      fi
    fi
    sleep 0.2; [ "$fw" = 1 ] && endfw; continue
  fi
  idle=0
  T=$(curl -s --max-time 20 -F "audio=@$W" "$SRV/stt" | sed -n 's/.*"transcript":"\([^"]*\)".*/\1/p')
  L=$(printf '%s' "$T" | tr 'A-Z' 'a-z')
  [ -n "$T" ] && say "heard: $T"
  case "$L" in
    *tars*|*taws*|*tarz*|*tarse*|*toes*|*tows*|*tose*|*tors*|*torus*|*haitars*|*hey*tar*) ;;
    *) sleep 0.15; [ "$fw" = 1 ] && endfw; continue ;;
  esac
  say "WAKE: $T"
  touch /run/techo5/tars_playing.lock
  led all 00ffff
  if [ "$fw" != 1 ] && [ -f /tmp/ack_listening.wav ]; then echod tools voice /tmp/ack_listening.wav >/dev/null 2>&1; fi
  led all 0044ff
  J=$(curl -s --max-time 60 -F "audio=@$W" "$SRV/voice_turn")
  U=$(printf '%s' "$J" | sed -n 's/.*"audio_url":"\([^"]*\)".*/\1/p')
  if [ -z "$U" ]; then
    say "no reply/offline"
    [ -f /tmp/err_offline.wav ] && echod tools voice /tmp/err_offline.wav >/dev/null 2>&1
    rm -f /run/techo5/tars_playing.lock "$OVR"; led off; sleep 0.3; continue
  fi
  curl -s --max-time 20 -o "$Q" "$SRV$U"
  sox "$Q" -r 16000 -c 1 -b 16 -e signed-integer "$O" 2>/dev/null
  led all ffffff
  echod tools voice "$O" >/dev/null 2>&1
  rm -f /run/techo5/tars_playing.lock "$OVR"
  sleep 0.4
  led off
done
