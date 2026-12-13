#!/bin/sh
set -eu

if [ "$#" -gt 0 ] && [ "$1" = "kor" ]; then
  exec "$@"
fi

if [ "$#" -gt 0 ] && [ "$1" = "kord" ]; then
  shift
fi

: "${KORD_PG_DSN:?KORD_PG_DSN is required}"
: "${KOR_INDEX_FILE:=/etc/kor/firestore.indexes.json}"
: "${KOR_APPLY_INDEXES:=true}"
: "${KOR_BACKFILL_FORCE:=false}"
: "${KOR_PG_WAIT_ATTEMPTS:=30}"

attempt=0
until kor index list -pg-dsn "$KORD_PG_DSN" >/dev/null 2>&1; do
  attempt=$((attempt + 1))
  if [ "$attempt" -ge "$KOR_PG_WAIT_ATTEMPTS" ]; then
    echo "kor entrypoint: postgres not ready after ${KOR_PG_WAIT_ATTEMPTS}s" >&2
    kor index list -pg-dsn "$KORD_PG_DSN"
    exit 1
  fi
  sleep 1
done

if [ "$KOR_APPLY_INDEXES" = "true" ] && [ -f "$KOR_INDEX_FILE" ]; then
  echo "kor entrypoint: applying indexes from $KOR_INDEX_FILE"
  kor index apply -pg-dsn "$KORD_PG_DSN" -file "$KOR_INDEX_FILE" -all
  echo "kor entrypoint: backfilling pending indexes"
  if [ "$KOR_BACKFILL_FORCE" = "true" ]; then
    kor index backfill -pg-dsn "$KORD_PG_DSN" -force
  else
    kor index backfill -pg-dsn "$KORD_PG_DSN"
  fi
fi

exec kord "$@"
