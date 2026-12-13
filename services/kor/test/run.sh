#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
KOR_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"

RAW_PROJECT_NAME="${COMPOSE_PROJECT_NAME:-omi-ci-kor}"
export COMPOSE_PROJECT_NAME="$(printf '%s' "$RAW_PROJECT_NAME" | tr '[:upper:]' '[:lower:]')"
export KOR_TEST_IMAGE="${KOR_TEST_IMAGE:-omi-selfhost-kor:ci}"
PROBE_IMAGE="omi-selfhost-kor-probe:ci"
COMPOSE="docker compose -f $SCRIPT_DIR/docker-compose.yml"

cleanup() {
  $COMPOSE down -v --remove-orphans >/dev/null 2>&1 || true
}
trap cleanup EXIT

wait_healthy() {
  local service="$1"
  local cid
  cid="$($COMPOSE ps -q "$service")"
  for _ in $(seq 1 40); do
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

check_indexes() {
  local out ready pending
  out="$($COMPOSE exec -T kor kor index list)"
  ready="$(printf '%s\n' "$out" | awk '$1 == "ready" && $2 ~ /^[0-9]+$/ {c++} END {print c+0}')"
  pending="$(printf '%s\n' "$out" | awk '$1 == "PENDING" && $2 ~ /^[0-9]+$/ {c++} END {print c+0}')"
  echo "Index status: ready=$ready pending=$pending"
  if [ "$ready" -ne 302 ] || [ "$pending" -ne 0 ]; then
    echo "Unexpected index counts (expected ready=302 pending=0)" >&2
    printf '%s\n' "$out" | head -n 20 >&2
    return 1
  fi
}

echo "Building Kor and probe images..."
docker build --network=host -t "$KOR_TEST_IMAGE" "$KOR_DIR"
docker build --network=host -t "$PROBE_IMAGE" -f "$SCRIPT_DIR/Dockerfile.probe" "$SCRIPT_DIR"

echo "Starting isolated Postgres 16 + Kor stack ($COMPOSE_PROJECT_NAME)..."
$COMPOSE down -v --remove-orphans >/dev/null 2>&1 || true
$COMPOSE up -d postgres kor
wait_healthy postgres
wait_healthy kor
check_indexes

NET_NAME="${COMPOSE_PROJECT_NAME}_default"
echo "Running pre-restart Firestore CRUD + composite-index probe..."
docker run --rm --network "$NET_NAME" -e FIRESTORE_EMULATOR_HOST=kor:6565 "$PROBE_IMAGE" pre

echo "Restarting Kor container to verify idempotent index bootstrap and persistence..."
$COMPOSE restart kor
wait_healthy kor
check_indexes

echo "Running post-restart verification probe..."
docker run --rm --network "$NET_NAME" -e FIRESTORE_EMULATOR_HOST=kor:6565 "$PROBE_IMAGE" post

echo "Checking Kor composite-index query metrics..."
METRICS="$($COMPOSE exec -T kor wget -qO- http://127.0.0.1:6566/metrics)"
INDEXED_COUNT="$(printf '%s\n' "$METRICS" | awk -F' ' '/^kord_query_path_total\{path="indexed"\}/{print $2}')"
echo "kord_query_path_total{path=\"indexed\"}=$INDEXED_COUNT"
if [ -z "$INDEXED_COUNT" ] || [ "${INDEXED_COUNT%.*}" -lt 1 ]; then
  echo "Expected kord_query_path_total{path=\"indexed\"} >= 1" >&2
  printf '%s\n' "$METRICS" | grep '^kord_query_path_total' >&2 || true
  exit 1
fi

echo "ALL KOR VERIFICATION CHECKS PASSED"
