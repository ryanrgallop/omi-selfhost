#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SERVICE_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"

RAW_PROJECT_NAME="${COMPOSE_PROJECT_NAME:-omi-ci-llm-shim}"
export COMPOSE_PROJECT_NAME="$(printf '%s' "$RAW_PROJECT_NAME" | tr '[:upper:]' '[:lower:]')"
export SHIM_IMAGE="${SHIM_IMAGE:-omi-selfhost-llm-shim:ci}"
export SHIM_TEST_IMAGE="${SHIM_TEST_IMAGE:-omi-selfhost-llm-shim-test:ci}"
COMPOSE="docker compose -f $SCRIPT_DIR/docker-compose.yml"

cleanup() {
  $COMPOSE down -v --remove-orphans >/dev/null 2>&1 || true
}
trap cleanup EXIT

wait_healthy() {
  local service="$1"
  local cid
  cid="$($COMPOSE ps -q "$service")"
  for _ in $(seq 1 30); do
    local status
    status="$(docker inspect -f '{{.State.Health.Status}}' "$cid" 2>/dev/null || echo "starting")"
    if [ "$status" = "healthy" ]; then
      return 0
    fi
    if [ "$status" = "unhealthy" ]; then
      echo "$service became unhealthy" >&2
      $COMPOSE logs "$service" >&2
      return 1
    fi
    sleep 1
  done
  echo "$service timed out waiting for healthy" >&2
  $COMPOSE logs "$service" >&2
  return 1
}

echo "Building llm-shim and test images..."
docker build --network=host -t "$SHIM_IMAGE" "$SERVICE_DIR"
docker build --network=host -t "$SHIM_TEST_IMAGE" -f "$SCRIPT_DIR/Dockerfile.test" "$SCRIPT_DIR"

echo "Starting isolated mock-openai + llm-shim stack ($COMPOSE_PROJECT_NAME)..."
$COMPOSE down -v --remove-orphans >/dev/null 2>&1 || true
$COMPOSE up -d mock-openai llm-shim
wait_healthy mock-openai
wait_healthy llm-shim

NET_NAME="${COMPOSE_PROJECT_NAME}_default"
echo "Running pytest suite against containerized llm-shim..."
docker run --rm --network "$NET_NAME" \
  -e SHIM_URL=http://llm-shim:8085 \
  -e MOCK_URL=http://mock-openai:9000 \
  -e EXPECTED_LLM_MODEL=byo-chat-model \
  -e EXPECTED_EMBED_MODEL=byo-embed-model \
  -e EXPECTED_LLM_KEY=test-llm-key \
  -e EXPECTED_EMBED_KEY=test-embed-key \
  "$SHIM_TEST_IMAGE"

echo "ALL LLM-SHIM VERIFICATION CHECKS PASSED"
