#!/usr/bin/env bash
# Quick diagnostics for the voice stack.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
if [[ -f .env ]]; then
  set -a
  # shellcheck disable=SC1091
  . ./.env
  set +a
fi
BIND="${TARS_BIND_ADDR:-127.0.0.1}"

echo "== host =="
uname -a
echo "GPU devices:"; ls -l /dev/kfd /dev/dri 2>&1 || true
echo "Audio sinks:"; (pactl list short sinks 2>/dev/null || true)
echo

echo "== containers =="
docker compose ps -a
echo

echo "== ollama GPU log lines =="
docker compose logs ollama 2>&1 | grep -iE 'inference compute|dropping integrated|library=|error|amdgpu' | tail -20 || true
echo

echo "== backend health =="
curl -fsS "http://${BIND}:8000/health" | python3 -m json.tool || true
echo

echo "== backend status =="
curl -fsS "http://${BIND}:8000/status" | python3 -m json.tool || true
