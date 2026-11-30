#!/bin/sh
# Generate pre-rendered chimes for button-daemon into /data/techo5-linux/pips/
# Rendered at 48 kHz stereo (plays directly via aplay -D hw:0,23, no resampling), normalized loud.
set -e
P=/data/techo5-linux/pips
mkdir -p "$P"
sox -n -r 48000 -c 2 -b 16 "$P/vol_pip.wav"    synth 0.070 sine 520 fade 0.005 0.070 0.020 gain -n -1
sox -n -r 48000 -c 2 -b 16 "$P/mute_on.wav"    synth 0.05 sine 520 synth 0.06 sine 380 fade 0.005 0.1 0.01 gain -n -1
sox -n -r 48000 -c 2 -b 16 "$P/mute_off.wav"   synth 0.05 sine 380 synth 0.06 sine 520 fade 0.005 0.1 0.01 gain -n -1
sox -n -r 48000 -c 2 -b 16 "$P/wake_chime.wav" synth 0.045 sine 480 synth 0.045 sine 640 fade 0.005 0.08 0.01 gain -n -1
echo "pips written to $P"
