#!/usr/bin/env bash
# Rebuild the TARS voice references from the source clip.
#
# Why the default is 6.1s, not a literal 48-58s slice:
#   The 48-58s window contains Cooper at ~48-50s ("a giant sarcastic robot")
#   and ~56s ("Probably help").  The cleanest continuous TARS-only line in the
#   source is the honesty calibration at 2:23.35-2:29.45 (6.1s, no music bed).
#   The 9.18s cue-light scene is kept as an alternate; it is TARS-only after
#   removing Cooper's lines, but retains the scene's music bed.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OUT="$ROOT/voice/tars_reference.wav"
OUT_ALT="$ROOT/voice/tars_reference_cue_light.wav"
URL="https://www.youtube.com/watch?v=0WmrsFzG-x4"

if [[ -f "$OUT" && -f "$OUT_ALT" && "${1:-}" != "--force" ]]; then
  echo "References already exist (use --force to rebuild):"
  echo "  $OUT"
  echo "  $OUT_ALT"
  exit 0
fi

command -v ffmpeg >/dev/null || { echo "ffmpeg is required" >&2; exit 1; }

YTDLP=()
if command -v yt-dlp >/dev/null 2>&1; then
  YTDLP=(yt-dlp)
elif command -v pipx >/dev/null 2>&1; then
  YTDLP=(pipx run yt-dlp)
else
  echo "yt-dlp or pipx is required (pipx install yt-dlp)" >&2
  exit 1
fi

TMP="$(mktemp -d "${TMPDIR:-/tmp}/tars-ref.XXXXXX")"
trap 'rm -rf "$TMP"' EXIT

echo "Downloading $URL ..."
if ! "${YTDLP[@]}" --no-playlist --js-runtimes node \
      -f "bestaudio/best" -o "$TMP/source.%(ext)s" "$URL"; then
  echo "Retrying without explicit JS runtime..."
  "${YTDLP[@]}" --no-playlist -f "bestaudio/best" -o "$TMP/source.%(ext)s" "$URL"
fi

SRC="$(find "$TMP" -maxdepth 1 -type f -name 'source.*' ! -name '*.part' | head -n1)"
[[ -n "$SRC" ]] || { echo "Download failed: no source file" >&2; exit 1; }

mkdir -p "$ROOT/voice"

# Default: 6.1s continuous TARS-only honesty calibration.
#   "Absolute honesty isn't always the most diplomatic nor the safest form
#    of communication with emotional beings."
# Source audio in this section is quiet but clean; +20 dB and a -3 dBFS peak
# limiter bring it to a useful reference level without clipping.
ffmpeg -hide_banner -loglevel error -y -i "$SRC" -ss 143.35 -t 6.10 \
  -af "volume=20dB,alimiter=limit=0.70:level=false,afade=t=in:st=0:d=0.03,afade=t=out:st=6.07:d=0.03" \
  -ac 1 -ar 24000 "$OUT"

# Alternate: 9.18s of TARS-only cue-light/humor lines, 150ms gaps.
#   51.02-55.45  "What a great idea. I have a cue light ..."
#   56.50-59.55  "Yeah, you can use it to find your way back ... airlock."
#   63.75-65.15  "That's 100%."
# Cooper's 48-50s and 56s lines are deliberately excluded.  This version
# retains the scene music bed; A/B tests showed slightly better cloning with
# the clean default, but the longer file satisfies a ~10s reference.
ffmpeg -hide_banner -loglevel error -y -i "$SRC" -filter_complex "
  [0:a]aresample=24000,atrim=start=51.02:end=55.45,asetpts=PTS-STARTPTS,afade=t=in:st=0:d=0.03,afade=t=out:st=4.40:d=0.03[a];
  [0:a]aresample=24000,atrim=start=56.50:end=59.55,asetpts=PTS-STARTPTS,afade=t=in:st=0:d=0.03,afade=t=out:st=3.02:d=0.03[b];
  [0:a]aresample=24000,atrim=start=63.75:end=65.15,asetpts=PTS-STARTPTS,afade=t=in:st=0:d=0.03,afade=t=out:st=1.37:d=0.03[c];
  anullsrc=r=24000:cl=mono,atrim=0:0.15[s1];
  anullsrc=r=24000:cl=mono,atrim=0:0.15[s2];
  [a][s1][b][s2][c]concat=n=5:v=0:a=1[out]
" -map "[out]" -ac 1 -ar 24000 -af "volume=4.7dB,alimiter=limit=0.89:level=false" "$OUT_ALT"

echo
echo "Wrote:"
for f in "$OUT" "$OUT_ALT"; do
  printf '  %s\n' "$f"
  ffprobe -v error -show_entries format=duration,size:stream=sample_rate,channels -of default=nw=1 "$f" | sed 's/^/    /'
  sha256sum "$f" | sed 's/^/    /'
done
