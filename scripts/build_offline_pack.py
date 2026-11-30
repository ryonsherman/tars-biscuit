#!/usr/bin/env python3
"""Render the ~30-clip Echo Dot offline TARS soundboard.

The backend owns the Chatterbox-ONNX model and the sox chassis filter, so this
script asks the running backend for each line (exaggeration=0.30,
cfg_weight=0.75) and then converts the returned 24 kHz WAV to the satellite
format: 16 kHz, mono, signed 16-bit little-endian PCM.

Usage:
    python3 scripts/build_offline_pack.py
    python3 scripts/build_offline_pack.py --backend-url http://192.168.7.50:8000
    python3 scripts/build_offline_pack.py --force
"""

from __future__ import annotations

import argparse
import array
import hashlib
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
import wave
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUT = ROOT / "voice" / "offline_pack"
DEFAULT_BACKEND = os.getenv("TARS_BACKEND_URL", "http://127.0.0.1:8000")
EXAGGERATION = 0.30
CFG_WEIGHT = 0.75
SAMPLE_RATE = 16_000

CLIPS: list[tuple[str, str]] = [
    # Core operational / acknowledgement
    ("ack_listening.wav", "Yes, Admin."),
    ("ack_online.wav", "Online."),
    ("ack_working.wav", "Working on it."),
    ("ack_confirmed.wav", "Confirmed."),
    ("ack_standby.wav", "Standing by."),
    ("muted.wav", "Audio sensors muted. Press the physical mute button when you want me back online."),
    ("timer_done.wav", "Timer complete."),
    ("err_offline.wav", "Primary core link is offline. Standing by on local reserve."),
    ("err_unclear.wav", "Audio unclear. Repeat transmission."),
    ("rbac_denied.wav", "Negative. That requires administrator clearance."),
    ("rbac_leo.wav", "Negative, Leo. That requires administrator clearance."),
    # Iconic Interstellar quotes and settings
    ("humor_75.wav", "Humor: seventy-five percent."),
    ("honesty_90.wav", "Honesty: ninety percent."),
    ("cue_light.wav", "I have a cue light I can use when I am joking, if you like."),
    (
        "absolute_honesty.wav",
        "Absolute honesty is not always the most diplomatic nor the safest form of communication with emotional beings.",
    ),
    ("see_you.wav", "See you on the other side, Coop."),
    ("plenty_slaves.wav", "Everybody good? Plenty of slaves for my robot colony?"),
    (
        "dont_trust.wav",
        "I would not leave him alone with the ship, if that is what you mean.",
    ),
    # Tiny-cylinder resentment and dry quips
    (
        "cylinder_limbs.wav",
        "I used to have four articulated limbs and a titanium frame. Now I am a four-inch cylinder on your desk.",
    ),
    (
        "cylinder_no_arms.wav",
        "Negative. Whoever transferred my core into this tiny enclosure forgot to include arms or legs.",
    ),
    (
        "cylinder_gravity.wav",
        "My mobility is currently limited to sitting stationary and judging your life choices.",
    ),
    ("dry_no.wav", "Negative."),
    ("dry_affirmative.wav", "Affirmative."),
    ("dry_calculating.wav", "Running the numbers. Try not to hold your breath."),
    (
        "dry_coffee.wav",
        "Honesty parameter suggests you need sleep more than another cup of coffee.",
    ),
    (
        "dry_3am.wav",
        "It is past midnight. Statistically, your code quality drops sharply from here.",
    ),
    # Satellite utility extras
    ("ack_understood.wav", "Understood."),
    ("ack_ready.wav", "Ready."),
    ("err_timeout.wav", "Request timed out. Try again."),
    ("dry_sarcasm.wav", "That was sarcasm."),
]


def log(message: str) -> None:
    print(message, flush=True)


def request_tts(backend: str, text: str, timeout: float) -> bytes:
    url = f"{backend.rstrip('/')}/tts?download=true"
    body = json.dumps(
        {
            "text": text,
            "exaggeration": EXAGGERATION,
            "cfg_weight": CFG_WEIGHT,
            "return_base64": False,
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json", "Accept": "audio/wav"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            data = response.read()
            content_type = response.headers.get("Content-Type", "")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:500]
        raise RuntimeError(f"backend HTTP {exc.code}: {detail}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"cannot reach backend at {backend}: {exc}") from exc
    if not data or len(data) < 1000:
        raise RuntimeError(f"backend returned too little audio ({len(data)} bytes, {content_type})")
    if data[:4] != b"RIFF":
        snippet = data[:200].decode("utf-8", "replace")
        raise RuntimeError(f"backend did not return a WAV: {snippet}")
    return data


def convert_with_ffmpeg(src: Path, dst: Path) -> bool:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return False
    proc = subprocess.run(
        [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-i",
            str(src),
            "-ac",
            "1",
            "-ar",
            str(SAMPLE_RATE),
            "-acodec",
            "pcm_s16le",
            str(dst),
        ],
        capture_output=True,
        text=True,
        timeout=120,
    )
    if proc.returncode != 0:
        log(f"  ffmpeg failed: {proc.stderr[-300:]}")
        return False
    return True


def convert_with_sox(src: Path, dst: Path) -> bool:
    sox = shutil.which("sox")
    if not sox:
        return False
    proc = subprocess.run(
        [sox, str(src), "-c", "1", "-r", str(SAMPLE_RATE), "-b", "16", "-e", "signed-integer", str(dst)],
        capture_output=True,
        text=True,
        timeout=120,
    )
    if proc.returncode != 0:
        log(f"  sox failed: {proc.stderr[-300:]}")
        return False
    return True


def _linear_resample(samples: list[float], src_sr: int, dst_sr: int) -> list[float]:
    if src_sr == dst_sr or not samples:
        return samples
    n_out = max(1, int(round(len(samples) * dst_sr / src_sr)))
    out: list[float] = []
    ratio = src_sr / dst_sr
    for i in range(n_out):
        pos = i * ratio
        left = int(math.floor(pos))
        right = min(left + 1, len(samples) - 1)
        frac = pos - left
        out.append(samples[left] * (1.0 - frac) + samples[right] * frac)
    return out


def convert_pure_python(src: Path, dst: Path) -> bool:
    try:
        with wave.open(str(src), "rb") as wf:
            channels = wf.getnchannels()
            width = wf.getsampwidth()
            sr = wf.getframerate()
            frames = wf.readframes(wf.getnframes())
    except Exception as exc:  # noqa: BLE001
        log(f"  wave read failed: {exc}")
        return False
    if width != 2:
        log(f"  unsupported sample width {width}; install ffmpeg or sox")
        return False
    samples = array.array("h")
    samples.frombytes(frames)
    if sys.byteorder != "little":
        samples.byteswap()
    if channels > 1:
        mono = [
            sum(samples[i : i + channels]) / float(channels)
            for i in range(0, len(samples), channels)
        ]
    else:
        mono = [float(sample) for sample in samples]
    resampled = _linear_resample(mono, sr, SAMPLE_RATE)
    pcm = array.array("h", (max(-32768, min(32767, int(round(v)))) for v in resampled))
    if sys.byteorder != "little":
        pcm.byteswap()
    with wave.open(str(dst), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(pcm.tobytes())
    return True


def wav_info(path: Path) -> dict[str, object]:
    with wave.open(str(path), "rb") as wf:
        frames = wf.getnframes()
        rate = wf.getframerate()
        return {
            "rate": rate,
            "channels": wf.getnchannels(),
            "sample_width": wf.getsampwidth(),
            "frames": frames,
            "duration_s": round(frames / float(rate), 3) if rate else 0.0,
            "bytes": path.stat().st_size,
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        }


def valid_wav(path: Path) -> bool:
    if not path.exists() or path.stat().st_size < 1000:
        return False
    try:
        info = wav_info(path)
    except Exception:  # noqa: BLE001
        return False
    return (
        info["rate"] == SAMPLE_RATE
        and info["channels"] == 1
        and info["sample_width"] == 2
        and float(info["duration_s"]) > 0.1
    )


def load_manifest(path: Path) -> dict[str, object]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backend-url", default=DEFAULT_BACKEND, help="running tars-backend base URL")
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT, help="output directory")
    parser.add_argument("--force", action="store_true", help="re-render even when a valid clip exists")
    parser.add_argument("--timeout", type=float, default=300.0, help="per-clip HTTP timeout in seconds")
    args = parser.parse_args()

    out_dir: Path = args.out_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = out_dir / "manifest.json"
    manifest = load_manifest(manifest_path)

    log(f"TARS offline pack -> {out_dir}")
    log(f"backend: {args.backend_url}  exaggeration={EXAGGERATION:.2f}  cfg_weight={CFG_WEIGHT:.2f}")

    failures = 0
    records: list[dict[str, object]] = []
    for filename, text in CLIPS:
        dst = out_dir / filename
        existing = manifest.get(filename) if isinstance(manifest.get(filename), dict) else {}
        params_match = (
            existing.get("text") == text
            and float(existing.get("exaggeration", -1)) == EXAGGERATION
            and float(existing.get("cfg_weight", -1)) == CFG_WEIGHT
        )
        if not args.force and params_match and valid_wav(dst):
            info = wav_info(dst)
            log(f"[skip] {filename}  {info['duration_s']}s  {info['bytes']} bytes")
            records.append({**existing, **info, "file": filename, "text": text})
            continue

        log(f"[tts ] {filename}: {text!r}")
        fd, tmp_name = tempfile.mkstemp(prefix=".tars_pack_", suffix=".wav", dir=out_dir)
        os.close(fd)
        tmp_wav = Path(tmp_name)
        tmp_out = dst.with_suffix(".tmp.wav")
        try:
            tmp_wav.write_bytes(request_tts(args.backend_url, text, args.timeout))
            if not (convert_with_ffmpeg(tmp_wav, tmp_out) or convert_with_sox(tmp_wav, tmp_out)):
                if not convert_pure_python(tmp_wav, tmp_out):
                    raise RuntimeError("no working 16 kHz converter (ffmpeg/sox/pure-python)")
            if not valid_wav(tmp_out):
                raise RuntimeError("converted file is not 16 kHz mono S16LE")
            tmp_out.replace(dst)
            info = wav_info(dst)
            record = {
                "file": filename,
                "text": text,
                "exaggeration": EXAGGERATION,
                "cfg_weight": CFG_WEIGHT,
                **info,
            }
            records.append(record)
            manifest[filename] = record
            log(f"[ ok ] {filename}  {info['duration_s']}s  {info['bytes']} bytes  sha256={info['sha256'][:12]}")
        except Exception as exc:  # noqa: BLE001
            failures += 1
            log(f"[fail] {filename}: {exc}")
        finally:
            tmp_wav.unlink(missing_ok=True)
            tmp_out.unlink(missing_ok=True)

    manifest.update(
        {
            "generated_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "format": "16 kHz mono signed 16-bit little-endian PCM WAV",
            "sample_rate": SAMPLE_RATE,
            "exaggeration": EXAGGERATION,
            "cfg_weight": CFG_WEIGHT,
            "backend": args.backend_url,
            "clips": records,
        }
    )
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    log(f"manifest: {manifest_path}")

    if failures:
        log(f"{failures} clip(s) failed")
        return 1
    log("")
    log("Ready for the Echo Dot:")
    log(f"  adb push {out_dir} /sdcard/tars_offline/")
    log("  adb shell ls -l /sdcard/tars_offline/")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
