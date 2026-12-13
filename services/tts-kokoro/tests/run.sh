#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SERVICE_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"

RAW_PROJECT_NAME="${COMPOSE_PROJECT_NAME:-omi-ci-oss-6}"
export COMPOSE_PROJECT_NAME="$(printf '%s' "$RAW_PROJECT_NAME" | tr '[:upper:]' '[:lower:]')"
export TTS_IMAGE="${TTS_IMAGE:-omi-selfhost-tts-kokoro:ci}"
export TTS_TEST_IMAGE="${TTS_TEST_IMAGE:-omi-selfhost-tts-kokoro-test:ci}"
COMPOSE="docker compose -f $SCRIPT_DIR/docker-compose.yml"

cleanup() {
  $COMPOSE down -v --remove-orphans >/dev/null 2>&1 || true
}
trap cleanup EXIT

wait_http_ready() {
  local service="$1"
  local port="$2"
  local cid
  cid="$($COMPOSE ps -q "$service")"
  for _ in $(seq 1 90); do
    if docker exec "$cid" curl -fsS "http://127.0.0.1:${port}/health" >/dev/null 2>&1; then
      return 0
    fi
    sleep 2
  done
  echo "$service timed out waiting for /health on :$port" >&2
  $COMPOSE logs "$service" >&2
  return 1
}

echo "Building tts-kokoro and test images..."
docker build --network=host -t "$TTS_IMAGE" "$SERVICE_DIR"
docker build --network=host -t "$TTS_TEST_IMAGE" -f "$SCRIPT_DIR/Dockerfile.test" "$SCRIPT_DIR"

echo "Starting isolated mock-external-tts, tts-local, and tts-external stack ($COMPOSE_PROJECT_NAME)..."
$COMPOSE down -v --remove-orphans >/dev/null 2>&1 || true
$COMPOSE up -d mock-external-tts tts-local tts-external
wait_http_ready tts-local 8095
wait_http_ready tts-external 8095

NET_NAME="${COMPOSE_PROJECT_NAME}_default"
echo "Running pytest suite against containerized tts-kokoro (TTS_MODE=local & TTS_MODE=external)..."
docker run --rm --network "$NET_NAME" \
  -e TTS_LOCAL_URL=http://tts-local:8095 \
  -e TTS_EXTERNAL_URL=http://tts-external:8095 \
  -e MOCK_TTS_URL=http://mock-external-tts:9002 \
  "$TTS_TEST_IMAGE"

echo "ALL TTS-KOKORO VERIFICATION CHECKS PASSED"
