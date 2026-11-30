#!/usr/bin/env bash
# Bring up the TARS voice stack with the right GPU overlay, then wait for the
# backend to report ready.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

if [[ -f .env ]]; then
  set -a
  # shellcheck disable=SC1091
  . ./.env
  set +a
fi

MODE="${TARS_GPU:-auto}"
if [[ "$MODE" == "auto" ]]; then
  if [[ -e /dev/kfd && -d /dev/dri ]] && lspci 2>/dev/null | grep -qiE 'amd|ati'; then
    MODE="amd"
  else
    MODE="cpu"
  fi
fi

case "$MODE" in
  amd)
    export COMPOSE_FILE="docker-compose.yml:docker-compose.amd.yml"
    echo "GPU: AMD ROCm overlay ($COMPOSE_FILE)"
    ;;
  cpu)
    export COMPOSE_FILE="docker-compose.yml"
    echo "GPU: CPU/CUDA base image ($COMPOSE_FILE)"
    ;;
  *)
    echo "TARS_GPU must be auto, amd or cpu (got: $MODE)" >&2
    exit 2
    ;;
esac

BIND="${TARS_BIND_ADDR:-127.0.0.1}"
docker compose up -d --build

echo "Waiting for ollama-init and tars-backend /health ..."
for _ in $(seq 1 180); do
  if curl -fsS "http://${BIND}:8000/health" -o /tmp/tars_health.json 2>/dev/null; then
    if python3 - <<'PY' 2>/dev/null
import json
d = json.load(open('/tmp/tars_health.json'))
raise SystemExit(0 if d.get('ready') else 1)
PY
    then
      echo "TARS backend is ready."
      break
    fi
  fi
  sleep 5
done

echo
docker compose ps
echo
if [[ -f /tmp/tars_health.json ]]; then
  python3 -m json.tool /tmp/tars_health.json
else
  echo "No /health response yet. Recent logs:" >&2
  docker compose logs --tail=80 ollama-init tars-backend >&2 || true
fi
