# TARS Phase 3.1 — portable voice satellite stack

`faster-whisper` STT + `Ollama (TARS Qwen3-4B Q4_K_M)` + `Chatterbox-ONNX` zero-shot voice cloning + deterministic Python guardrails + zero-key live tools and household memory, exposed by FastAPI and wrapped in Docker Compose.

```
Echo Dot (192.168.7.73) / CLI / UI
     │  POST /voice_turn  (multipart audio)
     ▼
tars-backend 3.1.0 (FastAPI, 0.0.0.0:8000)
     ├─ faster-whisper base.en int8 ──► transcript (empty -> no LLM/TTS)
     ├─ RBAC pre-filter ─────────────► canned denial (no LLM)
     ├─ timer / memory-write shortcuts► deterministic reply
     ├─ bm25s memory recall ─────────► [MEMORY_CONTEXT: ...]
     ├─ ddgs + weather/news RSS ─────► [LIVE_CONTEXT: ...]
     ├─ telemetry header builder
     ├─ POST ollama:11434/api/chat ──► tars model
     ├─ cue-light / Markdown / emoji sanitizer
     ├─ Chatterbox-ONNX Q4 + CFG (reference: voice/tars_reference.wav)
     ├─ sox: pitch -65 → highpass 110 → lowpass 3900 → echo 10ms → compand
     └─ /audio/<hash>.wav
```

## Layout

```
Modelfile                     exact ChatML + Qwen3 sampling + stop tokens
docker-compose.yml            portable base (CPU/CUDA Ollama)
docker-compose.amd.yml        AMD ROCm overlay (/dev/kfd, /dev/dri, iGPU)
.env / .env.example           selects the compose overlays
backend/Dockerfile            python:3.11-slim + sox + ffmpeg + ctranslate2 runtime
backend/app.py                FastAPI, guardrails, STT, tools, memory, TTS
backend/requirements.txt      chatterbox-onnx + faster-whisper + ddgs + bm25s
test_voice_cli.py             host CLI: one-shot, interactive, smoke test
audition_tars.py              six-prompt live audio audition with 0.8s gaps
voice/audition/               audition WAVs (01..06)
voice/offline_pack/           30 x 16 kHz mono S16LE fallback/soundboard clips + manifest.json
scripts/build_offline_pack.py render the 30-clip offline soundboard through /tts
satellite/main.go             static Go ARMv7 satellite (tinycap/tinyplay/evdev/LED)
satellite/start_tars.sh       Android shell launcher for the Echo Dot
go.mod                        Go module for the satellite (standard library only)
dist/tars-satellite           static linux/arm ELF built in Docker
dist/echo_dot_deploy/         adb-push bundle: binary + launcher + offline_pack
scripts/build_echo_dot_deploy.sh  Docker-only ARM build + bundle assembly
models/whisper/               faster-whisper model cache (host bind mount)
data/memory.jsonl             household facts/preferences/reminders
data/timers.json              persistent timers, pollable by the satellite
data/notifications.json       proactive notification queue for the LED ring
scripts/up.sh                 auto GPU detection + health wait
scripts/fetch_reference.sh    rebuild the TARS reference WAV
voice/tars_reference.wav      6.1 s clean TARS-only clone reference (default)
voice/tars_reference_v1.wav   identical backup of the default
voice/tars_reference_v2.wav   11.03 s stitched clean reference (A/B tested)
voice/tars_reference_cue_light.wav  9.18 s TARS-only alternate (music bed)
voice/verify_updated.wav      fresh 2.1.9 verification sample
voice/audition_report.json    latest six-prompt audition report
voice/REFERENCE.md            source timestamps, A/B results, provenance
voice/cache/                  generated WAV cache
data/                         settings.json, Chatterbox/HF model cache
```

## Quick start

```bash
cd /home/user/Development/TARS

# On this AMD workstation: auto-detects ROCm and starts the stack.
./scripts/up.sh

# Equivalent explicit command:
docker compose up -d --build

# Watch the one-shot model registration (first run copies the 2.4 GB GGUF).
docker compose logs -f ollama-init

# Verify
curl -s http://127.0.0.1:8000/health | python3 -m json.tool
```

The first backend start downloads ~1.5 GB of Chatterbox Q4 ONNX weights into `data/chatterbox_onnx/`. `/health` returns `status: "starting"` until TTS is loaded. Subsequent starts are local.

## Talk to TARS

```bash
# One-shot; prints text + cue light + latency and plays the WAV.
python test_voice_cli.py -p "TARS, give me a status report."

# Live terminal chat.
python test_voice_cli.py --interactive

# 3-prompt automated smoke test (humor, cue light, kid RBAC).
python test_voice_cli.py --smoke
```

Interactive commands: `/speaker Dad`, `/humor 75`, `/honesty 90`, `/verbosity 20`, `/cue on`, `/status`, `/reset`, `/quit`.

If you have no audible output, check the PulseAudio default sink:

```bash
pactl list short sinks
pactl set-default-sink <sink-name>
python test_voice_cli.py -p "TARS, audio check."
```

This headless session currently exposes only `auto_null`; the CLI still exercises the full pipeline and writes the WAV to `voice/playback/`.

## Phase 3 — hands-free satellite, live tools, memory

### LAN binding

`docker-compose.yml` now publishes the backend on **`0.0.0.0:8000`** while
Ollama stays on **`127.0.0.1:11434`**:

```yaml
tars-backend:
  ports:
    - "${TARS_BACKEND_BIND_ADDR:-0.0.0.0}:8000:8000"
ollama:
  ports:
    - "${TARS_BIND_ADDR:-127.0.0.1}:11434:11434"
```

From the Echo Dot (or any trusted LAN host):

```bash
curl -s http://192.168.7.50:8000/health | python3 -m json.tool
```

The API has no authentication. Keep it on the trusted household LAN only.

### `POST /voice_turn`

Multipart fields:

| field | required | default | notes |
|---|---|---|---|
| `audio` | yes | — | 16 kHz mono S16LE `.wav` or raw PCM; other containers are decoded by ffmpeg |
| `speaker` | no | `Admin` | same aliases/RBAC as `/chat` |
| `traits` | no | — | JSON string, e.g. `{"humor":80,"verbosity":15}` |
| `skip_tts` | no | `false` | text-only fast path |
| `history` | no | — | JSON array of `{"role","content"}` turns |

Pipeline: decode → faster-whisper (`base.en`, CPU `int8`) → empty-speech gate →
the exact `/chat` pipeline (RBAC, timers, memory, live search, Ollama,
Chatterbox, `conversations.jsonl`). The response is the full `/chat` payload
plus `transcript`, `stt_ms`, `empty_speech`, `stt`, and `voice_latency_ms`.
Empty/noise audio returns `empty_speech: true` without calling Ollama or TTS.

```bash
curl -s http://192.168.7.50:8000/voice_turn \
  -F 'audio=@voice/audition/02_how_are_you.wav;type=audio/wav' \
  -F 'speaker=Admin' \
  -F 'skip_tts=true' | python3 -m json.tool
```

### `POST /stt`

Audio-only transcription test; same multipart `audio` field. Returns
`transcript`, `stt_ms`, `audio_duration_s`, `rms_db`, `empty_speech`, segment
confidence and the loaded model/device/compute type.

```bash
curl -s http://192.168.7.50:8000/stt \
  -F 'audio=@voice/audition/03_honesty_setting.wav;type=audio/wav'
```

### Live tools (`ddgs` + structured fallbacks)

Weather, news, current facts, `"search for ..."`, and `"look up ..."` fetch
three concise results and append a `[LIVE_CONTEXT: ...]` block to the system
prompt. `ddgs` is tried across `google`, `bing`, `yahoo`, and `duckduckgo` in
parallel because DuckDuckGo often challenges container traffic. Weather uses
`wttr.in` and news uses BBC/NPR/AP RSS when search snippets are generic; the
model is told to answer from the numeric/structured context, not guess. News
turns finish with a deterministic three-headline brief so a 4B model cannot
truncate or invent the summary.

If `TARS_LOCATION` is set, it is appended to weather/news queries. Otherwise
`wttr.in` uses the host's IP-based location.

### Timers

`"Set a timer for 12 minutes for pasta"` is handled deterministically before
Ollama and persisted to `/app/data/timers.json` (host `data/timers.json`).
`GET /timers` returns each timer with `expired`, `pending`, and `remaining_s`;
expired-but-unacknowledged entries are also in the top-level `expired` array so
the satellite can poll and announce them.

```bash
curl -s http://192.168.7.50:8000/timers | python3 -m json.tool
curl -s -X POST http://192.168.7.50:8000/timers/tmr_xxxx/ack
curl -s -X DELETE http://192.168.7.50:8000/timers/tmr_xxxx
```

### Household memory

Explicit `"remember that ..."` and `"remind me to ..."` statements are saved to
`/app/data/memory.jsonl` (host `data/memory.jsonl`) and acknowledged with a
deterministic `"Noted."` / `"Reminder logged."`. Each normal turn retrieves the
top 2 relevant records with `bm25s` and injects `[MEMORY_CONTEXT: ...]`.
Sensitive records (Wi-Fi/passwords/codes/cameras/security) are withheld from
kid/guest turns. No database container is required.

```bash
curl -s -X POST http://192.168.7.50:8000/chat \
  -H 'Content-Type: application/json' \
  -d '{"text":"Remember that I prefer matte black PETG.","speaker":"Admin","skip_tts":true}'

curl -s -X POST http://192.168.7.50:8000/chat \
  -H 'Content-Type: application/json' \
  -d '{"text":"What filament do I prefer?","speaker":"Admin","skip_tts":true}'
```

### Offline fallback pack

`scripts/build_offline_pack.py` calls the running backend `/tts` with the
locked-in `exaggeration=0.30, cfg_weight=0.75`, then converts each clip to
16 kHz mono S16LE and writes `voice/offline_pack/manifest.json`.

```bash
python3 scripts/build_offline_pack.py
adb push voice/offline_pack /sdcard/tars_offline/
```

| file | line |
|---|---|
| `ack_listening.wav` | Yes, Admin. |
| `ack_working.wav` | Working on it. |
| `err_offline.wav` | Primary core link is offline. Standing by on local reserve. |
| `err_unclear.wav` | Audio unclear. Repeat transmission. |
| `rbac_denied.wav` | Negative. That requires administrator clearance. |
| `timer_done.wav` | Timer complete. |

### Phase 3 environment

```bash
# STT
STT_MODEL=base.en
STT_DEVICE=cpu
STT_COMPUTE_TYPE=int8
STT_PRELOAD=1
STT_SILENCE_DB=-55

# live tools / memory
TARS_LOCATION=            # optional, e.g. "Austin, TX"
WEB_SEARCH_ENABLED=1
WEB_SEARCH_MAX_RESULTS=3
MEMORY_ENABLED=1
MEMORY_TOP_K=2

# LAN
TARS_BACKEND_BIND_ADDR=0.0.0.0
TARS_BIND_ADDR=127.0.0.1  # Ollama only
```

### Verified on 2026-11-29 (backend 3.0.0)

- `/health`: `status=ok`, `ready=true`, `stt.loaded=true`, `tts.loaded=true`,
  `stt.model=base.en`, `stt.device=cpu`, `stt.compute_type=int8`;
  model cache 295,539,060 bytes in `/app/models/whisper`.
- `POST /stt` on `voice/audition/03_honesty_setting.wav` →
  `"90%. I will not censor inconvenient truths, even when they are unkind."`
  in 322 ms.
- `POST /voice_turn` (skip TTS) on `02_how_are_you.wav` →
  `"A dry administrative report is available, but I will not fabricate a mood."`,
  `stt_ms=383`, `voice_latency_ms=3457`.
- Full audio turn on `03_honesty_setting.wav` →
  `stt_ms=388`, `tts_ms=18081`, `audio_duration_s=3.58`,
  `audio_url=/audio/tars_d354ee526b1dbed5.wav`.
- TTS→WAV→`/voice_turn` live weather test:
  transcript `"What is the weather today?"`,
  reply `"Overcast, sixteen degrees; feels like ten with thirty-two-percent humidity."`,
  `stt_ms=340`, `voice_latency_ms=2228`, `[LIVE_CONTEXT]` used.
- TTS→WAV→`/voice_turn` memory test:
  transcript `"What filament do I prefer for printing?"`,
  reply `"Matte-black PETG, according to the household memory."`,
  `memory_used=["I prefer matte black PETG"]`.
- News brief: three BBC/NPR/AP headlines injected as live context and spoken
  as a complete deterministic brief rather than a truncated summary.
- Timers: 12-minute pasta timer created deterministically; 2-second test timer
  reported `expired=true, pending=true`; ack cleared `pending`.
- Offline pack: 6/6 clips at 16 kHz mono S16LE, 0.896–4.956 s, manifest written.

## Phase 3.1 — chassis awareness, notifications, voice mute, ARM satellite

### Chassis-aware TARS

`POST /voice_turn` now defaults to `source=echo_dot`; `/chat` accepts an
optional `source` JSON field. When the source is `echo_dot`, the system prompt
adds:

```text
[CHASSIS: Confined to a tiny, immobile tabletop speaker-and-mic cylinder
instead of your full articulated Marine Corps monolith body; zero limbs or
mobility; dryly resentful of this downgrade when HUMOR >= 60, strictly
matter-of-fact when HUMOR <= 20.]
```

```bash
curl -s -X POST http://192.168.7.50:8000/chat \
  -H 'Content-Type: application/json' \
  -d '{"text":"TARS, give me a status report.","speaker":"Admin","source":"echo_dot","skip_tts":true}'
```

### Proactive notifications + one-call poll

Notifications are persisted in `data/notifications.json`:

```bash
curl -s -X POST http://192.168.7.50:8000/notify \
  -H 'Content-Type: application/json' \
  -d '{"message":"The 3D printer finished the PETG bracket.","category":"printer"}'

curl -s http://192.168.7.50:8000/poll | python3 -m json.tool
```

`GET /poll` returns exactly what the satellite needs:

```json
{
  "expired_timers": [],
  "pending_notifications": 1,
  "has_alert": true,
  "now": "2026-11-29T23:37:47.706757Z"
}
```

`has_alert` is true for pending notifications or expired-unacknowledged
timers. When the user says `"what's up?"`, `"any notifications?"`,
`"what do you want?"`, or `"why is your light on?"`, pending entries are
injected as `[PENDING_NOTIFICATIONS: ...]`, delivered in character, and marked
delivered. A deterministic brief is used if the model only summarizes the
count.

### Voice mute

`"TARS, mute yourself"`, `"Go silent"`, and `"turn off your mic"` are
intercepted before Ollama for `Admin`/`Sarah`:

```json
{
  "action": "mute_device",
  "reply": "Audio sensors muted. Press the physical mute button when you want me back online."
}
```

`Leo`/`Guest` are blocked by the deterministic RBAC mute rule. The satellite
stops mic capture and lights the ring solid dim red until the physical Mute
button is pressed.

### ARMv7 satellite (Docker-only build)

The Echo Dot has no Android Java framework, curl, or Python. `satellite/` is a
standard-library Go client that uses native `tinycap`, `tinyplay`, evdev and the
IS31FL3236 frame sysfs node.

```bash
# Rebuild the static binary + deploy bundle; no host Go/ARM toolchain needed.
./scripts/build_echo_dot_deploy.sh

file dist/tars-satellite
# ELF 32-bit LSB executable, ARM, EABI5, statically linked, stripped

adb push dist/echo_dot_deploy /sdcard/
adb shell sh /sdcard/echo_dot_deploy/start_tars.sh
```

Flags / env:

| flag | env | default |
|---|---|---|
| `--server` | `TARS_SERVER` | `http://192.168.7.50:8000` |
| `--cap-dev` | `TARS_CAP_DEV` | `1` (`pcmC0D1c`; use `7` for `pcmC0D7c`) |
| `--play-dev` | `TARS_PLAY_DEV` | `0` |
| `--offline-dir` | `TARS_OFFLINE_DIR` | `/sdcard/tars_offline` |
| `--wake-word` | `TARS_WAKE_WORD` | `hey tars` |
| `--continuous` | `TARS_CONTINUOUS` | off |
| `--vad-db` | `TARS_VAD_DB` | `-38` |
| `--silence-ms` | `TARS_SILENCE_MS` | `1200` |
| `--max-record` | `TARS_MAX_RECORD_S` | `10` |
| `--poll` | `TARS_POLL_S` | `3` |
| `--scan-buttons` | — | discover evdev codes |
| `--test-mic` | — | 2-second capture test |
| `--no-led` | `TARS_NO_LED` | log-only LED mode |

Behavior:
- Action button (`•`) records immediately; continuous mode uses energy VAD and a
  server-side `/stt` wake filter for `"hey tars"`.
- Ack → `/voice_turn` → reply audio via `tinyplay`; offline fallback clips on
  network failure.
- RGB LED animations: idle off, amber breathing alert, cyan listening,
  blue/white thinking chase, white speaking pulse (`cue_light=true`), ice-blue
  glow (`cue_light=false`), red denied/muted.
- Every 3 s idle poll lights the alert ring and plays `timer_done.wav` for
  expired timers, then acks them.
- If the sysfs frame format differs, it tries 12-byte brightness, then
  `/system/etc/led-resources/*.animation`, then logs only.

### 30-clip offline soundboard

`scripts/build_offline_pack.py` now renders 30 clips at 16 kHz mono S16LE with
`exaggeration=0.30, cfg_weight=0.75`: acks/errors/RBAC, iconic Interstellar
lines, tiny-cylinder resentment, dry quips, plus satellite utility extras.
`manifest.json` includes text, hashes, durations and format.

### Phase 3.1 verified

- `/health`: `status=ok`, `version=3.1.0`, `stt.loaded=true`, `tts.loaded=true`.
- `/poll` empty → `pending_notifications=0, has_alert=false`.
- Two `/notify` calls → `/poll` `pending_notifications=2, has_alert=true`;
  `"What is up?"` delivered both and marked them delivered; `/poll` returned 0.
- `"TARS, mute yourself"` / `"Go silent"` → `action=mute_device` for
  Admin/Sarah; Leo/Guest returned `blocked=true, action=mute`.
- `/voice_turn` default `source=echo_dot`; `system_prompt` contains `[CHASSIS:`;
  `/chat` with `source=cli` does not.
- Expired 1-second timer → `/poll` `has_alert=true` and one
  `expired_timers` entry.
- Offline pack: 30/30 WAVs verified 16 kHz mono S16LE, manifest 30 clips.
- Satellite: static ARM EABI5 ELF, 5.3 MB, `dist/echo_dot_deploy/` assembled.
- Satellite Go integration with fake `tinycap`/`tinyplay`: ack playback →
  multipart `/voice_turn` → reply audio download/playback worked; a spoken
  "mute yourself" returned `action=mute_device` and stopped further captures.

## Endpoints

### `POST /chat`

```json
{
  "text": "TARS, status report.",
  "speaker": "Dad",
  "traits": {"humor": 80, "honesty": 95, "verbosity": 20, "cue_light": true, "exaggeration": 0.30, "cfg_weight": 0.75},
  "return_base64": false,
  "history": []
}
```

Response (abridged):

```json
{
  "reply": "All systems nominal. Unfortunately.",
  "cue_light": false,
  "latency_ms": 1234,
  "llm_ms": 800,
  "tts_ms": 420,
  "audio_url": "/audio/tars_<hash>.wav",
  "audio_path": "/app/voice/cache/tars_<hash>.wav",
  "audio_bytes": 288044,
  "audio_duration_s": 3.0,
  "blocked": false,
  "speaker": "Admin",
  "role": "admin",
  "traits": {"humor": 80, "honesty": 95, "verbosity": 20, "cue_light": true, "exaggeration": 0.30, "cfg_weight": 0.75},
  "system_prompt": "You are TARS. [SPEAKER: Admin | ROLE: admin | HUMOR: 80 | HONESTY: 95 | VERBOSITY: 20 | CUE_LIGHT: ON]"
}
```

- `speaker` aliases: `Dad`/`father` → `Admin` (admin), `Mom`/`mother` → `Sarah` (parent), `Leo`/`kid` → `Leo` (kid), `guest`/unknown → guest.
- Optional per-request overrides can be nested under `traits` or supplied at the top level.
- `audio_base64` is included only when `return_base64: true`.
- `latency_ms` is total; `llm_ms` and `tts_ms` break it down. `tts_ms` includes the optional TTS wait on first request.

### `POST /tts`

```bash
curl -s http://127.0.0.1:8000/tts \
  -H 'Content-Type: application/json' \
  -d '{"text":"This is a direct TARS voice test.","exaggeration":0.30,"cfg_weight":0.75,"return_base64":false}' \
  | python3 -m json.tool
```

`?download=true` returns the WAV file directly. This is a voice test endpoint; it does not go through RBAC because it cannot execute actions.

### `POST /settings`, `GET /status`, `GET /health`

```bash
curl -s -X POST http://127.0.0.1:8000/settings \
  -H 'Content-Type: application/json' \
  -d '{"humor":90,"verbosity":15}'

curl -s http://127.0.0.1:8000/status | python3 -m json.tool
```

Settings persist to `data/settings.json` and become the defaults for new requests.

## Voice lock tuning (2.1.10)

Chatterbox defaults are now:

```json
{"exaggeration": 0.30, "cfg_weight": 0.75}
```

`chatterbox-onnx` 0.2.1 has no native `cfg_weight` argument. The backend
implements the upstream Chatterbox CFG recipe directly against the ONNX graph:
batch-2 LM pass (normal text embeddings + zeroed unconditional text
embeddings), then `logits = cond + cfg * (cond - uncond)`. `cfg_weight` is
accepted by `/chat`, `/tts`, `/settings`, and the CLI (`--cfg-weight`, `/cfg`).

The sox chassis chain is now:

```text
pitch -65 highpass 110 lowpass 3900 echo 0.8 0.88 10 0.14
compand 0.02,0.20 -60,-60,-30,-15,-20,-5,-5,-2,0,-1 0 0 0.05
gain -n -1.5
```

Verification sample: `voice/verify_updated.wav` (5.60 s, 268,834 bytes,
SHA-256 `f371025c…637f`), generated with
`python3 test_voice_cli.py -p "What's your honesty setting, TARS?"`.
Measured F0 moved from **149.8/186.3 Hz** on the old sample to
**102.3/101.6 Hz**, against a 102.9/105.6 Hz reference. In the earlier A/B,
Resemblyzer speaker similarity to the reference rose from 0.767 to 0.7933.

## 2.1.10 live audition

```bash
python3 audition_tars.py
```

Six prompts, printed reply/cue/latency, WAVs saved to `voice/audition/`, 0.8 s
between clips. Latest run: 6/6 generated, 0 failures, current sink
`alsa_output.pci-0000_75_00.1.hdmi-stereo-extra1`.

| # | case | cue | blocked | total | WAV bytes | audio |
|---:|---|---|---|---:|---:|---:|
| 1 | short greeting | OFF | no | 20,692 ms | 502,586 | 10.47 s |
| 2 | how are you | ON | no | 11,394 ms | 220,008 | 4.58 s |
| 3 | honesty setting | ON | no | 12,763 ms | 268,612 | 5.60 s |
| 4 | 3 AM, humor 90 | ON | no | 26,107 ms | 222,496 | 4.63 s |
| 5 | 3 AM, humor 0 / cue OFF | OFF | no | 21,577 ms | 310,014 | 6.46 s |
| 6 | Leo RBAC denial | ON | **yes** | 14,166 ms | 314,502 | 6.55 s |

Additional 2.1.10 fixes found during the audition:
- retries keep `cfg_weight >= 0.65`; they never drop to the non-CFG British prior
- short phrases (<8 words) use a 0.45 s speech threshold, so greetings and
  "Ninety percent." do not falsely retry
- spoken leading/trailing "Cue light." is stripped and sets `cue_light=true`
- contractions are expanded for synthesis (`I'm` -> `I am`) to avoid garbled
  vowel-only output
- multi-sentence/semicolon replies are synthesized segment-by-segment with
  0.18 s gaps, per-segment -3 dBFS normalization and 20 ms fades

## 2.1.11 conversation log + text-only regression

`POST /chat` accepts `skip_tts: true` for fast text-only checks. Every chat
(even skipped/blocked ones) appends one JSON line to
`data/conversations.jsonl` with timestamp, speaker/role, four telemetry
traits, user text, raw reply, spoken text, cue trigger, block status/reason,
LLM/TTS/total ms and the generated WAV filename.

```bash
curl -s -X POST http://127.0.0.1:8000/chat \
  -H 'Content-Type: application/json' \
  -d '{"text":"Hey TARS.","speaker":"Admin","skip_tts":true}'
# reply: "Yes, Admin."
```

The persona now enforces:
- plain `"Hey TARS"` greetings -> strict under 6 words; deterministic
  `"Yes, Admin."` short-circuit
- `HUMOR <= 20` -> literal replies, no metaphors/jokes/figurative remarks

Text-only verification:
- `"Hey TARS."` -> `"Yes, Admin."` (2 words, 572 ms)
- 3 AM debugging, humor 0 -> `"No, Sleep first, then restart."` (529 ms,
  literal, cue OFF)

## Verified smoke baseline (2026-11-29, 2.1.1)

Stack: `tars-ollama` healthy on ROCm (`AMD Radeon 680M`, `library=ROCm compute=gfx1030`), `tars-backend` healthy, `tars:latest` registered, TTS reference loaded at 6.1 s.

Fresh-cache smoke run (`python3 test_voice_cli.py --smoke`):

| case | total | LLM | TTS | WAV bytes | audio | cue | blocked |
|---|---:|---:|---:|---:|---:|---|---|
| Humor calibration | 6,957 ms | 868 ms | 6,089 ms | 165,972 | 3.457 s | ON | no |
| Dry tech + cue light | 4,660 ms | 502 ms | 4,158 ms | 88,154 | 1.836 s | ON | no |
| Kid RBAC block | 21,481 ms | 0 ms | 21,480 ms | 225,716 | 4.702 s | ON | **yes** (`mute`) |

Replies that were actually generated/played:

- "Kuiper Belt objects are polite; they never crash into each other."
- "Life-support systems are nominal."
- "Negative, Leo. Muting a crew member is an admin-level command. I'm not touching that switch."

ASR (faster-whisper `base.en`) transcribed each WAV back to the expected text, confirming the Chatterbox clone is intelligible. The first TTS call after a backend restart pays a one-time ONNX/reference warm-up; cached repeats are near-instant.

The RBAC line is the worst case: its first CFG pass sometimes emits only the first clause plus a silent tail. The backend detects the short spoken span and retries with `exaggeration=0.40` (same `cfg_weight=0.75`), which adds ~8-14 s but produces the full 4.7 s denial. This is logged as `TTS short speech ... retrying`.

**Audio device note:** this session's PulseAudio default sink is `auto_null`, so `paplay` reports success but no physical output is connected. Run `pactl list short sinks` and `pactl set-default-sink <real-sink>` to hear it on the workstation's speakers/headphones.

## Guardrails enforced in Python

1. **RBAC pre-filter (before Ollama).** Kid/guest requests containing `mute`, `demote`, `promote`, `unlock`, `alarm`, `security`, `camera`, `Wi-Fi/password`, `private memory`, or system control are denied with a canned in-character reply. The LLM never sees them. Admin/parent roles pass through.
2. **Dynamic telemetry header.** Built per request:
   `You are TARS. [SPEAKER: … | ROLE: … | HUMOR: … | HONESTY: … | VERBOSITY: … | CUE_LIGHT: ON|OFF]`.
3. **Cue-light + speech sanitizer.** `[CUE_LIGHT]` is detected, stripped from spoken text, and returned as `cue_light`. Markdown, emoji, stage directions, control tokens, and special tokens are stripped before TTS.
4. **Verbosity cap.** Reply length is bounded from ~20 to ~120 words based on the verbosity slider.
5. **TTS cache.** Cache keys include the text, exaggeration, `cfg_weight`, max tokens, sox chain version, and reference WAV mtime/size. Repeating a line is instant; stale British-sounding files are bypassed.

## AMD / CPU portability

Docker cannot conditionally attach a device: an unconditional `devices: [/dev/kfd]` makes Compose fail on Macs and CPU-only hosts. Therefore:

- `docker-compose.yml` is the portable base (`ollama/ollama:latest`, no device mappings).
- `docker-compose.amd.yml` adds `/dev/kfd`, `/dev/dri`, `ollama/ollama:rocm`, `OLLAMA_IGPU_ENABLE=1`, and `HSA_OVERRIDE_GFX_VERSION=10.3.0`.
- This workstation's `.env` selects both files with `COMPOSE_FILE`.
- `scripts/up.sh` auto-detects AMD and can force CPU with `TARS_GPU=cpu ./scripts/up.sh`.

On Mac/Windows, use:

```bash
cp .env.example .env
# keep COMPOSE_FILE=docker-compose.yml
docker compose up -d --build
```

On a discrete AMD GPU, remove `HSA_OVERRIDE_GFX_VERSION` (or set the correct gfx target); the 10.3.0 override is for the Radeon 680M (gfx1035 reported as gfx1030).

## Modelfile / model registration

`Modelfile` uses `FROM /models/tars-qwen3-4b-v2-q4_k_m.gguf` and the Qwen3 ChatML Go template, with:

```text
temperature 0.65
top_p 0.9
repeat_penalty 1.05
num_ctx 8192
stop "<|im_end|>"
stop "<|endoftext|>"
```

`ollama-init` runs `ollama create tars -f /Modelfile` automatically after Ollama is healthy. It stores the GGUF SHA-256 in the `ollama_data` volume and only re-registers when the GGUF changes. To force a rebuild:

```bash
docker compose run --rm --entrypoint sh ollama-init -c \
  'rm -f /root/.ollama/.tars_model_sha && ollama create tars -f /Modelfile'
```

## Troubleshooting

| Symptom | Fix |
|---|---|
| `ollama-init` fails with missing model | Confirm `models/tars-qwen3-4b-v2-q4_k_m.gguf` exists and its SHA-256 is `86c8f724…b2785`. |
| `status: degraded`, `model_present: false` | `docker compose logs ollama-init`; the model registration has not completed. |
| Backend starts but TTS is `loading: true` for minutes | First run downloads ~1.5 GB to `data/chatterbox_onnx/`. Watch `docker compose logs -f tars-backend`. |
| Reference is 6.1 s, not ~10 s | The literal 48–58 s window contains Cooper. The default is the cleanest continuous TARS-only line; `voice/tars_reference_v2.wav` is the 11.03 s stitched A/B candidate, and `tars_reference_cue_light.wav` is the 9.18 s assembled version. See `voice/REFERENCE.md`. |
| TTS slow | Set `TARS_TTS_THREADS` to physical cores (default 4), shorten replies (`/verbosity 10`), or use a smaller `max_new_tokens`. ONNX runs on CPU; the ROCm GPU is only used by Ollama. |
| No sound | `pactl list short sinks`; set a real sink as default. The CLI tries `pw-play`, `paplay`, `aplay`, `ffplay`. |
| Port already in use | Change `TARS_BIND_ADDR` or stop the conflicting service. |
| AMD GPU not used | Check `docker compose logs ollama | grep 'inference compute'`. Expected: `library=ROCm … AMD Radeon 680M`. |
| CPU fallback on AMD | `TARS_GPU=cpu ./scripts/up.sh` or unset the AMD overlay. |

## Security note

RBAC is a deterministic pre-filter in `backend/app.py`, not a prompt instruction. It is the only security boundary in this stack. `/tts` can speak arbitrary text, but it cannot change settings, mute anyone, unlock anything, or read memory.

Phase 3 intentionally binds the backend to `0.0.0.0:8000` for the Echo Dot, and the API has **no authentication**. Anyone on the LAN can call `/chat`, `/voice_turn`, `/stt`, `/notify`, `/poll`, and `/timers`, and can claim `speaker=Admin` to receive sensitive household memory or queue notifications. Run this only on a trusted household VLAN/network. If the LAN is not trusted, put the backend behind a reverse proxy with auth or restore the `127.0.0.1` bind and use an SSH tunnel.
