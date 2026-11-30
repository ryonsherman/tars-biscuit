# TARS

- **Phase 3.1 voice stack (faster-whisper + Ollama + Chatterbox-ONNX + FastAPI + Echo Dot satellite):** [README_VOICE_STACK.md](README_VOICE_STACK.md)
- **Model / dataset / training handoff:** [HANDOFF.md](HANDOFF.md)
- **Reference voice provenance:** [voice/REFERENCE.md](voice/REFERENCE.md)

Quick start on this AMD workstation:

```bash
cd /home/user/Development/TARS
./scripts/up.sh
python3 test_voice_cli.py --interactive
```

One-shot:

```bash
python3 test_voice_cli.py -p "TARS, status report."
```

Six-prompt live audition (plays all clips with 0.8 s gaps):

```bash
python3 audition_tars.py
```

Build the static ARM Echo Dot satellite and adb deploy bundle (Docker only):

```bash
./scripts/build_echo_dot_deploy.sh
# dist/tars-satellite
# dist/echo_dot_deploy/{tars-satellite,start_tars.sh,offline_pack/,README.txt}
```
