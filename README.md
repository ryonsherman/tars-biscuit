# TARS-Biscuit

Turn an **Amazon Echo Dot (2nd Gen)** into a fully local, private **TARS** voice satellite — a deadpan
Marine-corps robot (from *Interstellar*) running entirely on your own hardware instead of Amazon's cloud.

This repo contains the whole end-to-end stack: the on-device Linux daemons that run on the Dot, and the
self-hosted voice backend (speech-to-text, LLM, and cloned-voice text-to-speech) that answers it.

> **Disclaimer:** Independent hobbyist project. Not affiliated with, endorsed by, or supported by Amazon
> (Echo/Alexa are trademarks of Amazon.com, Inc.) or Paramount Pictures (*Interstellar*/TARS). Use at your
> own risk — unlocking and reflashing a device can brick it. Keep backups.

---

## Architecture

```
                 Wi-Fi (LAN, no cloud)
  Echo Dot 2  ───────────────────────────▶  TARS backend (Docker)
  (TECHO5 Alpine)                            • Faster-Whisper  (STT)
   • tars-satellite loop  ── HTTP ──▶         • Ollama "tars"   (LLM)
   • button-daemon (LED/keys)                 • Chatterbox-ONNX (TTS, cloned voice)
```

### Hardware
- **Amazon Echo Dot (2nd Gen)** — model `RS03QR`, codename **`biscuit`**, MediaTek **MT8163** (4× Cortex-A53, armv7).
- 4× TI TLV320ADC3101 mic array, TLV320DAC3203/TLV320AIC3204 playback, ISSI **IS31FL3236** 12-RGB LED ring.
- Stock Fire OS is replaced with **TECHO5 Dot v1.0.83** (Alpine Linux), installed via TWRP after an
  `amonet` bootloader unlock. `echod` (TECHO5's daemon) initializes the audio + LED hardware.

### Backend (self-hosted, on an Arch Linux host)
- **STT:** `faster-whisper` (base.en, CPU int8).
- **LLM:** `Ollama` with a custom `tars` model (`Modelfile`) — TARS persona.
- **TTS:** `Chatterbox-ONNX`, cloned reference voice → 24 kHz WAV.

---

## Repository layout

| Path | What |
|---|---|
| `dot/` | On-device daemons that run on the Echo Dot (TECHO5 Alpine Linux). |
| `dot/tars-loop.sh` | Voice loop: mic → `.50` STT → wake → `.50` `/voice_turn` → play, with speech-band silence gating. |
| `dot/start_tars_boot.sh` | Rescue-safe boot takeover (waits for TECHO5 "healthy", holds `echod`, starts daemons). |
| `dot/rc.local` | Boot hook (TECHO5 runs it at the end of `boot.sh`). |
| `dot/button-daemon.go` + `dot/build-button-daemon.sh` | Static armv7 Go daemon: volume pips + 12-LED white arc, Action wake / double-tap cancel, Mute red ring. |
| `dot/generate_pips.sh` | Pre-renders the 48 kHz stereo chimes (`sox`). |
| `backend/` | FastAPI backend (`app.py`, `Dockerfile`, `requirements.txt`). |
| `satellite/` | Satellite client source (`main.go`) + `start_tars.sh`. |
| `scripts/` | Build/deploy helpers (Docker up/down, offline-pack, doctor, deploy bundle). |
| `docker-compose.yml`, `docker-compose.amd.yml` | Backend container orchestration. |
| `Modelfile` | Ollama model definition for the `tars` persona. |
| `.env.example` | Config template — copy to `.env` and fill in. |

---

## On-device daemons (`dot/`)

### `tars-loop.sh` — speech-gated voice loop
Capture a short window from the mic array (`echod tools mic`), downmix to 16 kHz mono (`sox`), compute the
**300–3400 Hz speech-band RMS**, and **drop the frame locally if it is below the gate** — so a quiet room
produces **zero network traffic**. On speech that contains the wake word it calls the backend `/voice_turn`
and plays the reply. Idle = dark ring.

### `start_tars_boot.sh` — rescue-proof boot persistence
The Echo Dot's TECHO5 has a watchdog: if `echod` doesn't stay up ~90 s, a trial slot reboots, and after 5
bad boots it drops to RESCUE. To be safe we **wait for TECHO5's `dmesg "healthy; slot committed"` marker**
(so the try counter is reset to 0) *before* doing `touch /run/techo5/hold; killall echod` and starting the
daemons. This can never trip the rescue path.

### `button-daemon` (Go) — stock-feel buttons + ring
- **Volume `+` / `-`**: steps a perceptual volume curve (`amixer PCM`), paints an `N`-of-12 white arc
  directly to `/sys/bus/i2c/devices/0-003f/frame`, and plays a chime pip via `aplay` (skipped while TARS is
  speaking, via `tars_playing.lock`).
- **Action `•`**: short press = wake (cyan ring + chime + `force_wake`); double-tap = stop TARS; hold = "Standing by."
- **Mute `⊘`**: toggles `/run/techo5/tars_muted` → solid red ring, mic capture paused.

> Note: the IS31FL3236 `frame` attribute takes a **72-char hex string** (12×RGB), not raw binary.

Build: `cd dot && ./build-button-daemon.sh` → `button-daemon-bin` (static armv7).

---

## Setup

### 1. Flash the Dot (TECHO5)
Follow the [TECHO5 Dot](https://github.com/HuskerMinion/techo5-dot) install: unlock with `amonet`, put the Dot in
TWRP, then run `tools/install-dot.py`. **Back up every boot partition first** (TWRP + `dd`) — see Recovery below.

### 2. Backend
```sh
cp .env.example .env      # fill in your values
docker compose up -d       # brings up STT+LLM+TTS API on :8000
```
Pull the `tars` LLM model per `Modelfile`.

### 3. Deploy the Dot daemons
Copy `dot/*` to the Dot (`ssh root@<DOT_IP>` over the TECHO5 USB console/SSH), then:
```sh
sh /data/techo5-linux/generate_pips.sh          # once: render chimes
# start_tars_boot.sh is launched by /data/techo5-linux/rc.local at boot
```
Set your backend URL inside `tars-loop.sh` (`SRV=`).

---

## Controls
| Button | Action |
|---|---|
| Volume + / − | Louder/quieter; white LED arc + chime |
| Action • (short) | Wake / listen immediately |
| Action • (double-tap) | Stop TARS |
| Action • (hold) | "Standing by." |
| Mute ⊘ | Red ring; mic paused |

---

## Recovery (rolling back to Fire OS)
- On-device: `to-twrp` puts TWRP back (`store/back-to-linux.sh` returns).
- From a host: restore the backed-up partitions (`boot_a/b`, `recovery`, `misc`, …) over `dd`/fastboot, or
  hold **Volume-Up** at power-on to enter TWRP.
- Never overwrite `lk`, `preloader`, or `tee` unless you know what you're doing.

---

## Non-affiliation
Echo and Alexa are trademarks of Amazon.com, Inc. TARS is a character from *Interstellar* (Paramount). This
is an independent, unofficial hobby project with no affiliation or endorsement.
