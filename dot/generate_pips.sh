#!/bin/sh
# Pre-rendered chimes for button-daemon -> /data/techo5-linux/pips/
# 48 kHz stereo (plays directly via aplay -D plughw:0,23). Leading 60 ms silence lets the TAS5760 amp
# wake from idle-mute before the tone, so the start of the chime is never swallowed.
set -e
P=/data/techo5-linux/pips
mkdir -p "$P"
sox -n -r 48000 -c 2 -b 16 "$P/vol_pip.wav"    synth 0.35 sine 520                  fade 0.01 0.35 0.05 pad 0.10 0.05 gain -n -1
sox -n -r 48000 -c 2 -b 16 "$P/mute_on.wav"    synth 0.18 sine 520 synth 0.18 sine 380 fade 0.01 0.34 0.04 pad 0.10 0.05 gain -n -1
sox -n -r 48000 -c 2 -b 16 "$P/mute_off.wav"   synth 0.18 sine 380 synth 0.18 sine 520 fade 0.01 0.34 0.04 pad 0.10 0.05 gain -n -1
sox -n -r 48000 -c 2 -b 16 "$P/wake_chime.wav" synth 0.18 sine 480 synth 0.18 sine 640 fade 0.01 0.34 0.04 pad 0.10 0.05 gain -n -1
echo "pips written to $P"
