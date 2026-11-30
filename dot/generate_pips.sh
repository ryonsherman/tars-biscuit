#!/bin/sh
# RAW 48k stereo S16 chimes for the resident stream (no lead pad; stream never closes).
# sox 14.4.2 safe (no remix).
set -e
P=/data/techo5-linux/pips
mkdir -p "$P"
sox -n -r 48000 -c 2 -b 16 -t raw "$P/vol_pip.raw"    synth 0.12 sine 587.3 fade t 0.005 0.12 0.04 gain -n -3
sox -n -r 48000 -c 2 -b 16 -t raw "$P/mute_on.raw"    synth 0.12 sine 320   fade t 0.005 0.12 0.04 gain -n -3
sox -n -r 48000 -c 2 -b 16 -t raw "$P/mute_off.raw"   synth 0.12 sine 520   fade t 0.005 0.12 0.04 gain -n -3
sox -n -r 48000 -c 2 -b 16 -t raw "$P/wake_chime.raw" synth 0.16 sine 760   fade t 0.005 0.16 0.05 gain -n -3
ls -l "$P"/*.raw 2>/dev/null
echo "raw pips written"
