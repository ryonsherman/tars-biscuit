#!/bin/sh
# TARS loop v10: two-stage wake ("Hey TARS" -> chime+cyan -> fresh follow-up), all playback through the
# resident stream via /run/techo5/play_pcm (pop-free, no echod voice), fresh temps, gate/norm guards.
trap 'rm -f /run/techo5/tars_playing.lock' EXIT INT TERM
SRV=http://192.168.7.50:8000
R=/tmp/ti.raw; W=/tmp/ti.wav; U2=/tmp/ti_up.wav; QW=/tmp/tr.wav
R2=/tmp/q2.raw; W2=/tmp/q2.wav; U3=/tmp/q2_up.wav
log=/data/techo5-linux/tars-loop.log
OP=/data/media/0/echo_dot_deploy/offline_pack
PIPS=/data/techo5-linux/pips
GATE=0.0020
FRAME=/sys/bus/i2c/devices/0-003f/frame
OVR=/run/techo5/led_override
led(){ [ -e /run/techo5/led_override ] && return 0; [ -e /run/techo5/tars_muted ] && return 0; case "$1" in off) printf '000000000000000000000000000000000000000000000000000000000000000000000000' > "$FRAME";; all) z=""; i=0; while [ $i -lt 12 ]; do z="$z$2"; i=$((i+1)); done; printf "$z" > "$FRAME";; esac; }
say(){ echo "$(date) tars: $*" >> "$log"; }
mix(){ sox -t raw -e signed-integer -b 24 -c 9 -r 16000 "$1" -c 1 -b 16 -e signed-integer "$2" remix 1 2 3 4 5 6 7 2>/dev/null; }
play_file(){
  case "$1" in
    *.raw) cp "$1" /tmp/tp.raw 2>/dev/null ;;
    *) sox "$1" -r 48000 -c 2 -b 16 -e signed-integer -t raw /tmp/tp.raw 2>/dev/null ;;
  esac
  [ -s /tmp/tp.raw ] || return 0
  echo /tmp/tp.raw > /run/techo5/play_pcm
  n=0; while [ -e /run/techo5/play_pcm ] && [ $n -lt 600 ]; do sleep 0.05; n=$((n+1)); done
}
for s in ack_listening err_offline; do [ -f "/tmp/$s.wav" ] || sox "$OP/$s.wav" -r 16000 -c 1 -b 16 -e signed-integer "/tmp/$s.wav" 2>/dev/null; done
idle=0
say "loop start v10 (two-stage wake, resident-stream playback)"
while :; do
  [ -e /run/techo5/tars_stop ] && { say "tars_stop"; exit 0; }
  [ -e /run/techo5/tars_muted ] && { sleep 1; continue; }
  rm -f "$R" "$W" "$U2"
  led off
  SECS=3.0; fw=0
  if [ -e /run/techo5/force_wake ]; then rm -f /run/techo5/force_wake; SECS=6.0; fw=1; fi
  /usr/local/bin/echod tools mic -t "$SECS" --raw "$R" >/dev/null 2>&1
  rm -f /run/techo5/tars_listening
  [ -s "$R" ] || { say "capture failed"; sleep 0.3; continue; }
  mix "$R" "$W"
  [ -s "$W" ] || { say "mix empty"; sleep 0.3; continue; }
  RMS=$(sox "$W" -n sinc 300-3400 stat 2>&1 | awk '/RMS .*amplitude/{print $3}')
  say "rms=$RMS fw=$fw"
  if [ "$fw" = 1 ]; then
    if awk -v r="$RMS" "BEGIN{exit (r+0 < 0.0010)?0:1}"; then say "force_wake: silence"; rm -f "$OVR" /run/techo5/tars_listening; led off; sleep 0.2; continue; fi
  else
    if awk -v r="$RMS" "BEGIN{exit (r+0 < $GATE)?0:1}"; then idle=$((idle+1)); sleep 0.2; continue; fi
  fi
  idle=0
  if awk -v r="$RMS" "BEGIN{exit (r+0 < 0.0015)?0:1}"; then cp "$W" "$U2"; else sox "$W" norm -6 "$U2" 2>/dev/null; fi
  [ -s "$U2" ] || cp "$W" "$U2"
  T=$(curl -s --max-time 25 -F "audio=@$U2" "$SRV/stt" | sed -n 's/.*"transcript":"\([^"]*\)".*/\1/p')
  L=$(printf '%s' "$T" | tr 'A-Z' 'a-z')
  say "stt=$T"
  if [ "$fw" != 1 ]; then
    case "$L" in
      *tars*|*taws*|*tarz*|*tarse*|*toes*|*tows*|*tose*|*tors*|*torus*|*haitars*|*hey*tar*) ;;
      *) say "no wake"; sleep 0.15; continue ;;
    esac
  fi
  say "WAKE: $T"
  REST=$(printf '%s' "$L" | sed -E 's/.*tars[[:space:]]*//')
  WORDS=$(printf '%s' "$REST" | wc -w)
  if [ "$fw" != 1 ]; then play_file "$PIPS/wake_chime.raw"; led all 00ffff; fi
  if [ "$fw" = 1 ] || [ "${WORDS:-0}" -ge 2 ]; then
    QARG="$U2"
  else
    rm -f "$R2" "$W2" "$U3"
    led all 00ffff
    /usr/local/bin/echod tools mic -t 6.0 --raw "$R2" >/dev/null 2>&1
    mix "$R2" "$W2"
    if [ ! -s "$W2" ]; then say "followup: no audio"; rm -f "$OVR" /run/techo5/tars_listening; led off; sleep 0.2; continue; fi
    RV=$(sox "$W2" -n sinc 300-3400 stat 2>&1 | awk '/RMS .*amplitude/{print $3}')
    say "followup rms=$RV"
    if awk -v r="$RV" "BEGIN{exit (r+0 < 0.0020)?0:1}"; then say "followup: silence"; rm -f "$OVR" /run/techo5/tars_listening; led off; sleep 0.2; continue; fi
    if awk -v r="$RV" "BEGIN{exit (r+0 < 0.0015)?0:1}"; then cp "$W2" "$U3"; else sox "$W2" norm -6 "$U3" 2>/dev/null; fi
    [ -s "$U3" ] || cp "$W2" "$U3"
    QARG="$U3"
  fi
  led all 0044ff
  J=$(curl -s --max-time 90 -F "audio=@$QARG" "$SRV/voice_turn")
  AU=$(printf '%s' "$J" | sed -n 's/.*"audio_url":"\([^"]*\)".*/\1/p')
  say "voice_turn len=${#J} url=$AU"
  if [ -z "$AU" ]; then
    say "no reply/offline"
    play_file /tmp/err_offline.wav
    rm -f "$OVR" /run/techo5/tars_listening; led off; sleep 0.3; continue
  fi
  curl -s --max-time 25 -o "$QW" "$SRV$AU"
  led all ffffff
  play_file "$QW"
  sleep 0.4
  rm -f "$OVR" /run/techo5/tars_listening
  led off
done
