#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SERVICE_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"

RAW_PROJECT_NAME="${COMPOSE_PROJECT_NAME:-omi-ci-oss-4}"
export COMPOSE_PROJECT_NAME="$(printf '%s' "$RAW_PROJECT_NAME" | tr '[:upper:]' '[:lower:]')"
export VECTOR_IMAGE="${VECTOR_IMAGE:-omi-selfhost-pinecone-qdrant:ci}"
export VECTOR_TEST_IMAGE="${VECTOR_TEST_IMAGE:-omi-selfhost-pinecone-qdrant-test:ci}"
export TEST_EMBED_DIMS="${TEST_EMBED_DIMS:-8}"
export TEST_INDEX_NAME="${TEST_INDEX_NAME:-omi-test}"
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

echo "Building pinecone-qdrant and test images..."
docker build --network=host -t "$VECTOR_IMAGE" "$SERVICE_DIR"
docker build --network=host -t "$VECTOR_TEST_IMAGE" -f "$SCRIPT_DIR/Dockerfile.test" "$SCRIPT_DIR"

echo "Starting isolated qdrant + pinecone-qdrant stack ($COMPOSE_PROJECT_NAME)..."
$COMPOSE down -v --remove-orphans >/dev/null 2>&1 || true
$COMPOSE up -d qdrant pinecone-qdrant
wait_healthy qdrant
wait_healthy pinecone-qdrant

NET_NAME="${COMPOSE_PROJECT_NAME}_default"
echo "Running pytest suite against containerized qdrant + pinecone-qdrant..."
docker run --rm --network "$NET_NAME" \
  -e VECTOR_URL=http://pinecone-qdrant:8090 \
  -e QDRANT_URL=http://qdrant:6333 \
  -e EXPECTED_EMBED_DIMS="$TEST_EMBED_DIMS" \
  -e EXPECTED_INDEX_NAME="$TEST_INDEX_NAME" \
  "$VECTOR_TEST_IMAGE"

echo "ALL PINECONE-QDRANT VERIFICATION CHECKS PASSED"
