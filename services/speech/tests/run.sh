#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SERVICE_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"

RAW_PROJECT_NAME="${COMPOSE_PROJECT_NAME:-omi-ci-speech}"
export COMPOSE_PROJECT_NAME="$(printf '%s' "$RAW_PROJECT_NAME" | tr '[:upper:]' '[:lower:]')"
export SPEECH_IMAGE="${SPEECH_IMAGE:-omi-selfhost-speech:ci}"
export SPEECH_TEST_IMAGE="${SPEECH_TEST_IMAGE:-omi-selfhost-speech-test:ci}"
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

echo "Building speech and test images..."
docker build --network=host -t "$SPEECH_IMAGE" "$SERVICE_DIR"
docker build --network=host -t "$SPEECH_TEST_IMAGE" -f "$SCRIPT_DIR/Dockerfile.test" "$SCRIPT_DIR"

echo "Starting isolated speech-local, mock-external-stt, and speech-external stack ($COMPOSE_PROJECT_NAME)..."
$COMPOSE down -v --remove-orphans >/dev/null 2>&1 || true
$COMPOSE up -d mock-external-stt speech-local
wait_http_ready speech-local 8080
$COMPOSE up -d speech-external
wait_http_ready speech-external 8080

NET_NAME="${COMPOSE_PROJECT_NAME}_default"
echo "Running synthetic 2-speaker verification suite (STT_MODE=local & STT_MODE=external)..."
docker run --rm --network "$NET_NAME" \
  -e SPEECH_LOCAL_URL=http://speech-local:8080 \
  -e SPEECH_EXTERNAL_URL=http://speech-external:8080 \
  -e MOCK_STT_URL=http://mock-external-stt:9001 \
  "$SPEECH_TEST_IMAGE"

echo "ALL SPEECH VERIFICATION CHECKS PASSED"
