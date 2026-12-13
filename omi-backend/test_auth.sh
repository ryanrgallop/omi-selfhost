#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"

RAW_PROJECT_NAME="${COMPOSE_PROJECT_NAME:-omi-ci-oss-8}"
export COMPOSE_PROJECT_NAME="$(printf '%s' "$RAW_PROJECT_NAME" | tr '[:upper:]' '[:lower:]')"
export KOR_TEST_IMAGE="${KOR_TEST_IMAGE:-omi-selfhost-kor:ci}"
export BACKEND_TEST_IMAGE="${BACKEND_TEST_IMAGE:-omi-selfhost-backend:ci-oss-8}"
COMPOSE="docker compose -f $SCRIPT_DIR/auth-test-compose.yml"

cleanup() {
  $COMPOSE down -v --remove-orphans >/dev/null 2>&1 || true
}
trap cleanup EXIT

wait_healthy() {
  local service="$1"
  local cid
  cid="$($COMPOSE ps -q "$service")"
  for _ in $(seq 1 60); do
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

if [ "${SKIP_BUILD:-0}" != "1" ]; then
  echo "Building Kor and omi-backend images..."
  docker build --network=host -t "$KOR_TEST_IMAGE" "$ROOT_DIR/services/kor"
  docker build --network=host -f "$ROOT_DIR/omi-backend/Dockerfile" -t "$BACKEND_TEST_IMAGE" "$ROOT_DIR"
fi

echo "Running unit tests inside omi-backend image..."
docker run --rm -i \
  "$BACKEND_TEST_IMAGE" \
  sh -c 'cat > /tmp/test_auth.py && pytest -q -p no:cacheprovider -o markers=integration -m "not integration" /tmp/test_auth.py' \
  < "$ROOT_DIR/tests/test_auth.py"

echo "Starting isolated Postgres 16 + Kor + Redis + omi-backend stack ($COMPOSE_PROJECT_NAME, zero Firebase Auth emulator)..."
$COMPOSE down -v --remove-orphans >/dev/null 2>&1 || true
$COMPOSE up -d postgres kor redis omi-backend omi-backend-single
wait_healthy postgres
wait_healthy kor
wait_healthy redis
wait_healthy omi-backend
wait_healthy omi-backend-single

NET_NAME="${COMPOSE_PROJECT_NAME}_default"
echo "Running container integration tests against live stack..."
docker run --rm -i \
  --network "$NET_NAME" \
  -e OMI_AUTH_TEST_BASE_URL="http://omi-backend:8080" \
  -e OMI_AUTH_TEST_SINGLE_USER_URL="http://omi-backend-single:8080" \
  "$BACKEND_TEST_IMAGE" \
  sh -c 'cat > /tmp/test_auth.py && pytest -q -p no:cacheprovider -o markers=integration -m "integration" /tmp/test_auth.py' \
  < "$ROOT_DIR/tests/test_auth.py"

echo "ALL NATIVE AUTH UNIT + CONTAINER INTEGRATION TESTS PASSED"
