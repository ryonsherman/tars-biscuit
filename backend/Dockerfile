FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    HF_HUB_DISABLE_TELEMETRY=1 \
    TOKENIZERS_PARALLELISM=false \
    OMP_NUM_THREADS=4 \
    STT_MODEL=base.en \
    STT_DEVICE=cpu \
    STT_COMPUTE_TYPE=int8 \
    STT_MODEL_DIR=/app/models/whisper

# sox = TARS chassis filter; ffmpeg = reference/audio + STT fallback;
# libsndfile = soundfile/WAV decode; libgomp1 = ctranslate2 CPU runtime.
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        sox \
        libsox-fmt-all \
        ffmpeg \
        curl \
        ca-certificates \
        libsndfile1 \
        libgomp1 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# requirements.txt includes python-multipart for /voice_turn + /stt uploads,
# faster-whisper (ctranslate2 CPU int8), ddgs, and bm25s.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py .

RUN mkdir -p /app/voice/cache /app/voice/offline_pack /app/data /app/models/whisper

EXPOSE 8000

HEALTHCHECK --interval=15s --timeout=5s --start-period=60s --retries=20 \
    CMD curl -fsS http://127.0.0.1:8000/health >/dev/null || exit 1

CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8000"]
