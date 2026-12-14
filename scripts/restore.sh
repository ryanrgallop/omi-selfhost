#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

usage() {
  cat <<'EOF'
Usage: scripts/restore.sh [options] <BACKUP_DIR_OR_TAR_GZ>

Verify and restore an omi-selfhost backup (created by scripts/backup.sh) into
either a clean-volume or existing Docker Compose stack.

Options:
  -p, --project NAME   Docker Compose project name (default: $COMPOSE_PROJECT_NAME)
  -f, --file FILE      Compose file (repeatable; default: docker-compose.yml)
      --yes            Skip interactive confirmation prompt
      --no-start       Restore data stores and volumes without starting app services
      --verify-only    Verify manifest, SHA256SUMS, and dump headers without modifying the stack
  -h, --help           Show this help message
EOF
}

log() {
  printf '[omi-restore %s] %s\n' "$(date -u +%FT%TZ)" "$*"
}

die() {
  printf '[omi-restore ERROR] %s\n' "$*" >&2
  exit 1
}

PROJECT="${COMPOSE_PROJECT_NAME:-}"
COMPOSE_FILES=()
BACKUP_INPUT=""
ASSUME_YES=0
NO_START=0
VERIFY_ONLY=0

while [ "$#" -gt 0 ]; do
  case "$1" in
    -p|--project)
      [ "$#" -ge 2 ] || die "Missing argument for $1"
      PROJECT="$2"
      shift 2
      ;;
    -f|--file)
      [ "$#" -ge 2 ] || die "Missing argument for $1"
      COMPOSE_FILES+=("$2")
      shift 2
      ;;
    --yes|-y)
      ASSUME_YES=1
      shift
      ;;
    --no-start)
      NO_START=1
      shift
      ;;
    --verify-only)
      VERIFY_ONLY=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    -*)
      die "Unknown option: $1"
      ;;
    *)
      [ -z "$BACKUP_INPUT" ] || die "Unexpected positional argument: $1"
      BACKUP_INPUT="$1"
      shift
      ;;
  esac
done

[ -n "$BACKUP_INPUT" ] || { usage >&2; die "Backup directory or .tar.gz archive is required"; }
[ -e "$BACKUP_INPUT" ] || die "Backup path not found: $BACKUP_INPUT"

command -v docker >/dev/null 2>&1 || die "docker CLI is required"
command -v python3 >/dev/null 2>&1 || die "python3 is required"

if [ "${#COMPOSE_FILES[@]}" -eq 0 ]; then
  COMPOSE_FILES=("$ROOT_DIR/docker-compose.yml")
fi

if [ -z "$PROJECT" ]; then
  PROJECT="$(basename "$ROOT_DIR" | tr '[:upper:]' '[:lower:]')"
fi

compose() {
  local args=(docker compose -p "$PROJECT")
  local f
  for f in "${COMPOSE_FILES[@]}"; do
    args+=(-f "$f")
  done
  "${args[@]}" "$@"
}

service_cid() {
  compose ps -a -q "$1" 2>/dev/null | head -n 1 | tr -d '[:space:]'
}

running_cid() {
  compose ps -q "$1" 2>/dev/null | head -n 1 | tr -d '[:space:]'
}

inspect_env() {
  local cid="$1"
  local key="$2"
  local fallback="${3:-}"
  docker inspect "$cid" | python3 -c '
import json, sys
key, fallback = sys.argv[1], sys.argv[2]
data = json.load(sys.stdin)
envs = (data[0].get("Config") or {}).get("Env") or [] if data else []
for entry in envs:
    if isinstance(entry, str) and entry.startswith(key + "="):
        print(entry.split("=", 1)[1], end="")
        sys.exit(0)
print(fallback, end="")
' "$key" "$fallback"
}

inspect_network() {
  docker inspect "$1" | python3 -c '
import json, sys
data = json.load(sys.stdin)
nets = ((data[0].get("NetworkSettings") or {}).get("Networks") or {}) if data else {}
if nets:
    print(next(iter(nets.keys())), end="")
'
}

inspect_image() {
  docker inspect --format '{{.Config.Image}}' "$1"
}

inspect_typesense_api_key() {
  local cid="$1"
  docker inspect "$cid" | python3 -c '
import json, sys
data = json.load(sys.stdin)
if not data:
    sys.exit(0)
cfg = data[0].get("Config") or {}
args = (cfg.get("Cmd") or []) + (data[0].get("Args") or [])
for i, tok in enumerate(args):
    if tok == "--api-key" and i + 1 < len(args):
        print(args[i + 1], end="")
        sys.exit(0)
    if isinstance(tok, str) and tok.startswith("--api-key="):
        print(tok.split("=", 1)[1], end="")
        sys.exit(0)
for entry in cfg.get("Env") or []:
    if isinstance(entry, str) and entry.startswith("TYPESENSE_API_KEY="):
        print(entry.split("=", 1)[1], end="")
        sys.exit(0)
'
}

EXTRACT_TMP=""
cleanup() {
  if [ -n "$EXTRACT_TMP" ] && [ -d "$EXTRACT_TMP" ]; then
    rm -rf "$EXTRACT_TMP"
  fi
}
trap cleanup EXIT

BACKUP_DIR=""
if [ -f "$BACKUP_INPUT" ]; then
  EXTRACT_TMP="$(mktemp -d)"
  chmod 700 "$EXTRACT_TMP"
  log "Extracting backup archive: $BACKUP_INPUT"
  tar -C "$EXTRACT_TMP" -xzf "$BACKUP_INPUT"
  if [ -f "$EXTRACT_TMP/manifest.json" ]; then
    BACKUP_DIR="$EXTRACT_TMP"
  else
    MATCH="$(find "$EXTRACT_TMP" -mindepth 2 -maxdepth 2 -name manifest.json | head -n 1)"
    [ -n "$MATCH" ] || die "Could not locate manifest.json inside archive: $BACKUP_INPUT"
    BACKUP_DIR="$(dirname "$MATCH")"
  fi
elif [ -d "$BACKUP_INPUT" ]; then
  BACKUP_DIR="$(python3 -c 'import os, sys; print(os.path.abspath(sys.argv[1]))' "$BACKUP_INPUT")"
else
  die "Unsupported backup input: $BACKUP_INPUT"
fi

# 1. Verify manifest and SHA256SUMS before touching any container or volume
log "Verifying backup integrity (manifest + SHA256SUMS)..."
python3 - "$BACKUP_DIR" <<'PY'
import hashlib, json, os, sys

backup_dir = sys.argv[1]
manifest_path = os.path.join(backup_dir, "manifest.json")
sums_path = os.path.join(backup_dir, "SHA256SUMS")

if not os.path.isfile(manifest_path):
    raise SystemExit(f"Missing manifest.json in {backup_dir}")
if not os.path.isfile(sums_path):
    raise SystemExit(f"Missing SHA256SUMS in {backup_dir}")

with open(manifest_path, "r", encoding="utf-8") as fh:
    manifest = json.load(fh)
if manifest.get("format_version") != 1:
    raise SystemExit(f"Unsupported backup format_version: {manifest.get('format_version')!r}")

verified = 0
with open(sums_path, "r", encoding="utf-8") as fh:
    for lineno, raw in enumerate(fh, 1):
        line = raw.rstrip("\r\n")
        if not line:
            continue
        parts = line.split("  ", 1)
        if len(parts) != 2:
            raise SystemExit(f"Malformed SHA256SUMS line {lineno}: {line!r}")
        expected, rel = parts
        target = os.path.normpath(os.path.join(backup_dir, rel))
        if os.path.commonpath([backup_dir, target]) != backup_dir:
            raise SystemExit(f"Invalid relative path in SHA256SUMS: {rel!r}")
        if not os.path.isfile(target):
            raise SystemExit(f"Missing artifact listed in SHA256SUMS: {rel}")
        h = hashlib.sha256()
        with open(target, "rb") as afh:
            for chunk in iter(lambda: afh.read(1024 * 1024), b""):
                h.update(chunk)
        actual = h.hexdigest()
        if actual != expected:
            raise SystemExit(f"SHA-256 mismatch for {rel}: expected {expected}, got {actual}")
        verified += 1

if verified == 0:
    raise SystemExit("SHA256SUMS contained 0 entries")
print(f"Verified {verified} backup artifacts (created_at_utc={manifest.get('created_at_utc')}, source_project={manifest.get('project')})")
PY

[ -f "$BACKUP_DIR/postgres/kor.dump" ] || die "Backup missing postgres/kor.dump"
[ -f "$BACKUP_DIR/volumes/omi_state.tar.gz" ] || die "Backup missing volumes/omi_state.tar.gz"
[ -f "$BACKUP_DIR/volumes/llm_shim_files.tar.gz" ] || die "Backup missing volumes/llm_shim_files.tar.gz"

if [ "$VERIFY_ONLY" -eq 1 ]; then
  log "Verifying archive and database dump headers..."
  docker run --rm -i postgres:16-alpine pg_restore --list < "$BACKUP_DIR/postgres/kor.dump" >/dev/null
  tar -tzf "$BACKUP_DIR/volumes/omi_state.tar.gz" >/dev/null
  tar -tzf "$BACKUP_DIR/volumes/llm_shim_files.tar.gz" >/dev/null
  if [ -f "$BACKUP_DIR/typesense/snapshot.tar.gz" ]; then
    tar -tzf "$BACKUP_DIR/typesense/snapshot.tar.gz" >/dev/null
  fi
  if [ -f "$BACKUP_DIR/redis/dump.rdb" ]; then
    docker run --rm -i redis:7-alpine sh -c 'cat > /tmp/check.rdb && redis-check-rdb /tmp/check.rdb >/dev/null' \
      < "$BACKUP_DIR/redis/dump.rdb"
  fi
  log "Verify-only check passed."
  exit 0
fi

if [ "$ASSUME_YES" -ne 1 ]; then
  if [ ! -t 0 ]; then
    die "Non-interactive restore requires --yes"
  fi
  printf "This will OVERWRITE all data in Compose project '%s' from %s. Continue? [y/N] " "$PROJECT" "$BACKUP_INPUT"
  read -r REPLY
  case "$REPLY" in
    y|Y|yes|YES) ;;
    *) die "Restore aborted by user." ;;
  esac
fi

log "Restoring backup into Compose project=$PROJECT"

# 2. Stop writer/application services and ensure Compose network & named volumes exist
log "Preparing Compose volumes and stopping application services..."
compose stop omi-backend omi-pusher omi-finalizer scheduler llm-shim pinecone-qdrant kor >/dev/null 2>&1 || true
compose up --no-start --no-build >/dev/null

PQ_CID="$(service_cid pinecone-qdrant)"
LLM_CID="$(service_cid llm-shim)"
SCHED_CID="$(service_cid scheduler)"
TS_CID_STUB="$(service_cid typesense)"
REDIS_CID_STUB="$(service_cid redis)"

[ -n "$PQ_CID" ] || die "pinecone-qdrant container stub missing after compose up --no-start"
[ -n "$LLM_CID" ] || die "llm-shim container stub missing after compose up --no-start"
[ -n "$SCHED_CID" ] || die "scheduler container stub missing after compose up --no-start"

HELPER_IMG="$(inspect_image "$PQ_CID")"

# 3. Restore Postgres / Kor
log "Restoring Postgres/Kor..."
compose up -d --wait --no-build postgres
PG_CID="$(running_cid postgres)"
[ -n "$PG_CID" ] || die "postgres container failed to start"
PG_USER="$(inspect_env "$PG_CID" POSTGRES_USER omi)"
PG_DB="$(inspect_env "$PG_CID" POSTGRES_DB omi)"
COMPOSE_NET="$(inspect_network "$PG_CID")"
[ -n "$COMPOSE_NET" ] || die "Could not determine Docker network for project '$PROJECT'"

if [ "$PG_DB" != "postgres" ]; then
  docker exec -i "$PG_CID" psql -U "$PG_USER" -d postgres -v ON_ERROR_STOP=1 \
    -v target_db="$PG_DB" <<'SQL' >/dev/null
SELECT pg_terminate_backend(pid)
FROM pg_stat_activity
WHERE datname = :'target_db' AND pid <> pg_backend_pid();
SQL
  docker exec "$PG_CID" psql -U "$PG_USER" -d postgres -v ON_ERROR_STOP=1 \
    -c "DROP DATABASE IF EXISTS \"$PG_DB\";" >/dev/null
  docker exec "$PG_CID" psql -U "$PG_USER" -d postgres -v ON_ERROR_STOP=1 \
    -c "CREATE DATABASE \"$PG_DB\" OWNER \"$PG_USER\";" >/dev/null
else
  docker exec "$PG_CID" psql -U "$PG_USER" -d "$PG_DB" -v ON_ERROR_STOP=1 \
    -c "DROP SCHEMA IF EXISTS public CASCADE; CREATE SCHEMA public AUTHORIZATION \"$PG_USER\";" >/dev/null
fi

docker exec -i "$PG_CID" pg_restore -U "$PG_USER" -d "$PG_DB" --no-owner --no-privileges --exit-on-error \
  < "$BACKUP_DIR/postgres/kor.dump"

EXPECTED_PG_DOCS="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["stores"]["postgres"]["documents_count"])' "$BACKUP_DIR/manifest.json")"
RESTORED_PG_DOCS="$(docker exec "$PG_CID" psql -U "$PG_USER" -d "$PG_DB" -Atc \
  "SELECT CASE WHEN to_regclass('public.documents') IS NOT NULL THEN (SELECT count(*) FROM documents) ELSE -1 END" \
  | tr -d '[:space:]')"
if [ "$EXPECTED_PG_DOCS" -ge 0 ] && [ "$RESTORED_PG_DOCS" != "$EXPECTED_PG_DOCS" ]; then
  die "Postgres documents count mismatch: expected $EXPECTED_PG_DOCS, restored $RESTORED_PG_DOCS"
fi
log "Postgres/Kor restored and verified (documents=$RESTORED_PG_DOCS)"

# 4. Restore Qdrant collections via native snapshot upload API
log "Restoring Qdrant collections..."
compose up -d --wait --no-build qdrant

# Remove any existing collections so restore reflects the backup exactly
docker run --rm -i --network "$COMPOSE_NET" --entrypoint python3 "$HELPER_IMG" - <<'PY'
import json, urllib.parse, urllib.request
base = "http://qdrant:6333"
with urllib.request.urlopen(f"{base}/collections", timeout=30) as r:
    cols = [c["name"] for c in (json.load(r).get("result") or {}).get("collections") or []]
for name in cols:
    enc = urllib.parse.quote(name, safe="")
    req = urllib.request.Request(f"{base}/collections/{enc}", method="DELETE")
    with urllib.request.urlopen(req, timeout=120):
        pass
PY

QDRANT_COLS_JSON="$BACKUP_DIR/qdrant/collections.json"
if [ -f "$QDRANT_COLS_JSON" ]; then
  QDRANT_COL_ROWS="$(python3 - "$QDRANT_COLS_JSON" <<'PY'
import json, sys
for item in json.load(open(sys.argv[1], encoding="utf-8")):
    print(f"{item['name']}\t{item['points_count']}")
PY
)"
  if [ -n "$QDRANT_COL_ROWS" ]; then
    while IFS=$'\t' read -r col expected_pts; do
      [ -n "$col" ] || continue
      SNAP_FILE="$BACKUP_DIR/qdrant/${col}.snapshot"
      [ -f "$SNAP_FILE" ] || die "Missing Qdrant snapshot file: $SNAP_FILE"
      log "  Uploading Qdrant snapshot: $col (expected points=$expected_pts)"
      docker run --rm -i --network "$COMPOSE_NET" --entrypoint python3 "$HELPER_IMG" -c '
import http.client, json, os, sys, tempfile, urllib.parse, urllib.request, uuid

col = sys.argv[1]
expected_pts = int(sys.argv[2])
enc = urllib.parse.quote(col, safe="")
boundary = f"----omi-restore-{uuid.uuid4().hex}"

with tempfile.NamedTemporaryFile(prefix="qdrant-snap-", suffix=".snapshot", delete=True) as tmp:
    while True:
        chunk = sys.stdin.buffer.read(1024 * 1024)
        if not chunk:
            break
        tmp.write(chunk)
    tmp.flush()
    file_size = os.fstat(tmp.fileno()).st_size

    head = (
        f"--{boundary}\r\n"
        f"Content-Disposition: form-data; name=\"snapshot\"; filename=\"{col}.snapshot\"\r\n"
        f"Content-Type: application/octet-stream\r\n\r\n"
    ).encode("utf-8")
    tail = f"\r\n--{boundary}--\r\n".encode("utf-8")
    total_len = len(head) + file_size + len(tail)

    conn = http.client.HTTPConnection("qdrant", 6333, timeout=600)
    conn.putrequest("POST", f"/collections/{enc}/snapshots/upload?priority=snapshot&wait=true")
    conn.putheader("Content-Type", f"multipart/form-data; boundary={boundary}")
    conn.putheader("Content-Length", str(total_len))
    conn.endheaders()
    conn.send(head)
    tmp.seek(0)
    while True:
        chunk = tmp.read(1024 * 1024)
        if not chunk:
            break
        conn.send(chunk)
    conn.send(tail)
    resp = conn.getresponse()
    body = resp.read().decode("utf-8", errors="replace")
    conn.close()
    if resp.status not in (200, 201):
        raise SystemExit(f"Qdrant snapshot upload for {col!r} failed ({resp.status}): {body}")

with urllib.request.urlopen(f"http://qdrant:6333/collections/{enc}", timeout=30) as r:
    actual_pts = int((json.load(r).get("result") or {}).get("points_count") or 0)
if actual_pts != expected_pts:
    raise SystemExit(f"Qdrant {col!r} points mismatch: expected {expected_pts}, restored {actual_pts}")
' "$col" "$expected_pts" < "$SNAP_FILE"
    done <<< "$QDRANT_COL_ROWS"
  fi
fi
log "Qdrant collections restored and verified"

# 5. Restore Typesense (if included in backup)
if [ -f "$BACKUP_DIR/typesense/snapshot.tar.gz" ]; then
  log "Restoring Typesense snapshot..."
  compose stop typesense >/dev/null 2>&1 || true
  TS_IMG="$(inspect_image "$TS_CID_STUB")"
  docker run --rm -i --user 0:0 --volumes-from "$TS_CID_STUB" --entrypoint sh "$TS_IMG" -c \
    'rm -rf /data/* /data/.[!.]* /data/..?* 2>/dev/null || true; tar -C /data -xzf -' \
    < "$BACKUP_DIR/typesense/snapshot.tar.gz"
  compose up -d --wait --no-build typesense

  TS_CID="$(running_cid typesense)"
  [ -n "$TS_CID" ] || die "typesense container failed to start after restore"
  TS_API_KEY="$(inspect_typesense_api_key "$TS_CID")"
  [ -n "$TS_API_KEY" ] || die "Could not read TYPESENSE_API_KEY from restored typesense container"

  TYPESENSE_API_KEY="$TS_API_KEY" docker run --rm -i \
    --network "$COMPOSE_NET" \
    -e TYPESENSE_API_KEY \
    --entrypoint python3 "$HELPER_IMG" -c '
import json, os, sys, urllib.request

expected = {c["name"]: int(c["num_documents"]) for c in json.load(sys.stdin)}
req = urllib.request.Request(
    "http://typesense:8108/collections",
    headers={"X-TYPESENSE-API-KEY": os.environ["TYPESENSE_API_KEY"]},
)
with urllib.request.urlopen(req, timeout=30) as r:
    actual = {c["name"]: int(c.get("num_documents") or 0) for c in json.load(r)}

for name, count in expected.items():
    if name not in actual:
        raise SystemExit(f"Restored Typesense missing collection: {name}")
    if actual[name] != count:
        raise SystemExit(f"Typesense {name!r} doc count mismatch: expected {count}, restored {actual[name]}")
' < "$BACKUP_DIR/typesense/collections.json"
  log "Typesense restored and verified"
else
  log "Typesense snapshot not present in backup; skipping"
fi

# 6. Restore Redis RDB (converting cleanly to AOF for --appendonly yes)
if [ -f "$BACKUP_DIR/redis/dump.rdb" ]; then
  log "Restoring Redis RDB..."
  compose stop redis >/dev/null 2>&1 || true
  REDIS_IMG="$(inspect_image "$REDIS_CID_STUB")"
  docker run --rm -i --volumes-from "$REDIS_CID_STUB" --entrypoint sh "$REDIS_IMG" -c '
    set -eu
    rm -rf /data/* /data/.[!.]* /data/..?* 2>/dev/null || true
    cat > /data/dump.rdb
    redis-check-rdb /data/dump.rdb >/dev/null
    redis-server --dir /data --dbfilename dump.rdb --appendonly no --save "" --daemonize yes >/dev/null
    attempt=0
    until redis-cli ping >/dev/null 2>&1; do
      attempt=$((attempt + 1))
      [ "$attempt" -lt 100 ] || { echo "ephemeral redis failed to start" >&2; exit 1; }
      sleep 0.1
    done
    redis-cli CONFIG SET appendonly yes >/dev/null
    attempt=0
    while [ "$(redis-cli INFO persistence | tr -d "\r" | awk -F: "/^aof_rewrite_in_progress:/{print \$2}")" != "0" ]; do
      attempt=$((attempt + 1))
      [ "$attempt" -lt 600 ] || { echo "redis AOF rewrite timed out" >&2; exit 1; }
      sleep 0.1
    done
    redis-cli SHUTDOWN NOSAVE >/dev/null 2>&1 || true
  ' < "$BACKUP_DIR/redis/dump.rdb"
  compose up -d --wait --no-build redis
  log "Redis restored and verified"
else
  log "Redis RDB not present in backup; skipping"
fi

# 7. Restore omi_state volume and verify every file byte-for-byte
log "Restoring omi_state volume..."
docker run --rm -i --user 0:0 --volumes-from "$SCHED_CID" --entrypoint sh "$HELPER_IMG" -c \
  'rm -rf /data/omi-state/* /data/omi-state/.[!.]* /data/omi-state/..?* 2>/dev/null || true; tar --numeric-owner -C /data/omi-state -xzpf - && chown -R 10001:10001 /data/omi-state' \
  < "$BACKUP_DIR/volumes/omi_state.tar.gz"

if [ -f "$BACKUP_DIR/volumes/omi_state.sha256" ]; then
  RESTORED_OMI_SHA="$(docker run --rm -i --user 0:0 --volumes-from "${SCHED_CID}:ro" --entrypoint python3 "$HELPER_IMG" - <<'PY'
import hashlib, os
root = "/data/omi-state"
entries = []
for cur, dirs, files in os.walk(root):
    dirs.sort()
    files.sort()
    for name in files:
        full = os.path.join(cur, name)
        if os.path.islink(full):
            continue
        rel = os.path.relpath(full, root)
        h = hashlib.sha256()
        with open(full, "rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                h.update(chunk)
        entries.append((h.hexdigest(), rel))
for digest, rel in sorted(entries, key=lambda x: x[1]):
    print(f"{digest}  {rel}")
PY
)"
  printf '%s\n' "$RESTORED_OMI_SHA" | python3 -c '
import sys
expected = open(sys.argv[1], "r", encoding="utf-8").read().strip()
actual = sys.stdin.read().strip()
if expected != actual:
    exp_lines = set(expected.splitlines()) if expected else set()
    act_lines = set(actual.splitlines()) if actual else set()
    missing = sorted(exp_lines - act_lines)[:5]
    extra = sorted(act_lines - exp_lines)[:5]
    raise SystemExit(f"omi_state SHA-256 mismatch! missing={missing} extra={extra}")
' "$BACKUP_DIR/volumes/omi_state.sha256"
  OMI_FILE_COUNT="$(wc -l < "$BACKUP_DIR/volumes/omi_state.sha256" | tr -d '[:space:]')"
  log "omi_state restored and byte-verified (files=$OMI_FILE_COUNT)"
fi

# 8. Restore llm_shim_files volume and verify every file byte-for-byte
log "Restoring llm_shim_files volume..."
docker run --rm -i --user 0:0 --volumes-from "$LLM_CID" --entrypoint sh "$HELPER_IMG" -c \
  'rm -rf /data/files/* /data/files/.[!.]* /data/files/..?* 2>/dev/null || true; tar --numeric-owner -C /data/files -xzpf - && chown -R 10001:10001 /data/files && chmod 700 /data/files' \
  < "$BACKUP_DIR/volumes/llm_shim_files.tar.gz"

if [ -f "$BACKUP_DIR/volumes/llm_shim_files.sha256" ]; then
  RESTORED_LLM_SHA="$(docker run --rm -i --user 0:0 --volumes-from "${LLM_CID}:ro" --entrypoint python3 "$HELPER_IMG" - <<'PY'
import hashlib, os
root = "/data/files"
entries = []
for cur, dirs, files in os.walk(root):
    dirs.sort()
    files.sort()
    for name in files:
        full = os.path.join(cur, name)
        if os.path.islink(full):
            continue
        rel = os.path.relpath(full, root)
        h = hashlib.sha256()
        with open(full, "rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                h.update(chunk)
        entries.append((h.hexdigest(), rel))
for digest, rel in sorted(entries, key=lambda x: x[1]):
    print(f"{digest}  {rel}")
PY
)"
  printf '%s\n' "$RESTORED_LLM_SHA" | python3 -c '
import sys
expected = open(sys.argv[1], "r", encoding="utf-8").read().strip()
actual = sys.stdin.read().strip()
if expected != actual:
    exp_lines = set(expected.splitlines()) if expected else set()
    act_lines = set(actual.splitlines()) if actual else set()
    missing = sorted(exp_lines - act_lines)[:5]
    extra = sorted(act_lines - exp_lines)[:5]
    raise SystemExit(f"llm_shim_files SHA-256 mismatch! missing={missing} extra={extra}")
' "$BACKUP_DIR/volumes/llm_shim_files.sha256"
  LLM_FILE_COUNT="$(wc -l < "$BACKUP_DIR/volumes/llm_shim_files.sha256" | tr -d '[:space:]')"
  log "llm_shim_files restored and byte-verified (files=$LLM_FILE_COUNT)"
fi

# 9. Bring full stack up healthy (unless --no-start)
if [ "$NO_START" -eq 0 ]; then
  log "Starting full stack and waiting for healthchecks..."
  compose up -d --wait --no-build
  log "All services healthy. Restore complete for project=$PROJECT."
else
  log "Restore complete (--no-start; application services remain stopped)."
fi
