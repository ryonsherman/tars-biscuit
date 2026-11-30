#!/bin/sh
# TARS loop v5: speech-band gate(0.022), proper /poll alert, lock trap, respects led_override + mute.
trap 'rm -f /run/techo5/tars_playing.lock' EXIT INT TERM
SRV=http://192.168.7.50:8000
R=/tmp/ti.raw; W=/tmp/ti.wav; Q=/tmp/tr.wav; O=/tmp/to.wav
log=/data/techo5-linux/tars-loop.log
OP=/data/media/0/echo_dot_deploy/offline_pack
GATE=0.022
led(){ [ -e /run/techo5/led_override ] && return 0; echod tools led "$@" >/dev/null 2>&1; }
say(){ echo "$(date) tars: $*" >> "$log"; }
for s in ack_listening ack_working err_offline; do
  [ -f "/tmp/$s.wav" ] || sox "$OP/$s.wav" -r 16000 -c 1 -b 16 -e signed-integer "/tmp/$s.wav" 2>/dev/null
done
idle=0
say "loop start v5 (gate=$GATE bandpass)"
while :; do
  [ -e /run/techo5/tars_stop ] && { say "tars_stop flag"; exit 0; }
  if [ -e /run/techo5/tars_muted ]; then led all cc0000; sleep 1; continue; fi
  led off
  SECS=3.5
  if [ -e /run/techo5/force_wake ]; then rm -f /run/techo5/force_wake; SECS=4.5; led all 00ffff; fi
  echod tools mic -t "$SECS" --raw "$R" >/dev/null 2>&1
  sox -t raw -e signed-integer -b 24 -c 9 -r 16000 "$R" -c 1 -b 16 -e signed-integer "$W" 2>/dev/null
  [ -s "$W" ] || { sleep 0.3; continue; }
  RMS=$(sox "$W" -n sinc 300-3400 stat 2>&1 | awk '/RMS .*amplitude/{print $3}')
  if awk -v r="$RMS" "BEGIN{exit (r+0 < $GATE)?0:1}"; then
    idle=$((idle+1))
    if [ $((idle % 3)) -eq 0 ]; then
      A=$(curl -s --max-time 3 "$SRV/poll" | grep -o '"has_alert":true')
      if [ -n "$A" ] && [ ! -e /run/techo5/tars_muted ] && [ ! -e /run/techo5/led_override ]; then
        touch /run/techo5/has_alert
        led all ff8800
      else
        rm -f /run/techo5/has_alert
      fi
    fi
    sleep 0.2; continue
  fi
  idle=0
  T=$(curl -s --max-time 20 -F "audio=@$W" "$SRV/stt" | sed -n 's/.*"transcript":"\([^"]*\)".*/\1/p')
  L=$(printf '%s' "$T" | tr 'A-Z' 'a-z')
  [ -n "$T" ] && say "heard: $T"
  case "$L" in
    *tars*|*taws*|*tarz*|*tarse*|*toes*|*tows*|*tose*|*tors*|*torus*|*haitars*|*hey*tar*) ;;
    *) sleep 0.15; continue ;;
  esac
  say "WAKE: $T"
  led all 00ffff
  [ -f /tmp/ack_listening.wav ] && echod tools voice /tmp/ack_listening.wav >/dev/null 2>&1
  led all 0044ff
  J=$(curl -s --max-time 60 -F "audio=@$W" "$SRV/voice_turn")
  U=$(printf '%s' "$J" | sed -n 's/.*"audio_url":"\([^"]*\)".*/\1/p')
  if [ -z "$U" ]; then
    say "no reply/offline"
    [ -f /tmp/err_offline.wav ] && echod tools voice /tmp/err_offline.wav >/dev/null 2>&1
    led off; sleep 0.3; continue
  fi
  curl -s --max-time 20 -o "$Q" "$SRV$U"
  sox "$Q" -r 16000 -c 1 -b 16 -e signed-integer "$O" 2>/dev/null
  led all ffffff
  touch /run/techo5/tars_playing.lock
  echod tools voice "$O" >/dev/null 2>&1
  rm -f /run/techo5/tars_playing.lock
  sleep 0.4
  led off
done
