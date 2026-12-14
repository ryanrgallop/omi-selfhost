#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

usage() {
  cat <<'EOF'
Usage: scripts/backup.sh [options] [OUTPUT_DIR]

Create a consistent point-in-time backup of an omi-selfhost Docker Compose stack.
Covers Postgres/Kor, Qdrant, Typesense, Redis, local audio/state (omi_state),
and uploaded chat files (llm_shim_files).

Options:
  -o, --output DIR     Destination backup directory (default: ./backups/omi-backup-<UTC>)
  -p, --project NAME   Docker Compose project name (default: $COMPOSE_PROJECT_NAME or auto-detect)
  -f, --file FILE      Compose file (repeatable; default: docker-compose.yml)
      --archive        Bundle backup into <OUTPUT_DIR>.tar.gz and remove staging directory
      --include-env    Copy .env into config/.env (chmod 600; encrypt before off-host transfer)
      --skip-redis     Skip Redis RDB snapshot
      --skip-typesense Skip Typesense snapshot
  -h, --help           Show this help message

Notes:
  - Model caches (kokoro_cache, speech_hf_cache) are intentionally excluded.
  - Keep .env (specifically OMI_ENCRYPTION_SECRET and OMI_AUTH_JWT_SECRET) backed up
    separately in an encrypted vault unless --include-env is passed on encrypted storage.
EOF
}

log() {
  printf '[omi-backup %s] %s\n' "$(date -u +%FT%TZ)" "$*"
}

die() {
  printf '[omi-backup ERROR] %s\n' "$*" >&2
  exit 1
}

PROJECT="${COMPOSE_PROJECT_NAME:-}"
COMPOSE_FILES=()
OUTPUT_DIR=""
ARCHIVE=0
INCLUDE_ENV=0
SKIP_REDIS=0
SKIP_TYPESENSE=0

while [ "$#" -gt 0 ]; do
  case "$1" in
    -o|--output)
      [ "$#" -ge 2 ] || die "Missing argument for $1"
      OUTPUT_DIR="$2"
      shift 2
      ;;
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
    --archive)
      ARCHIVE=1
      shift
      ;;
    --include-env)
      INCLUDE_ENV=1
      shift
      ;;
    --skip-redis)
      SKIP_REDIS=1
      shift
      ;;
    --skip-typesense)
      SKIP_TYPESENSE=1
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
      [ -z "$OUTPUT_DIR" ] || die "Unexpected positional argument: $1"
      OUTPUT_DIR="$1"
      shift
      ;;
  esac
done

command -v docker >/dev/null 2>&1 || die "docker CLI is required"
command -v python3 >/dev/null 2>&1 || die "python3 is required"

if [ "${#COMPOSE_FILES[@]}" -eq 0 ]; then
  COMPOSE_FILES=("$ROOT_DIR/docker-compose.yml")
fi

compose() {
  local args=(docker compose)
  if [ -n "$PROJECT" ]; then
    args+=(-p "$PROJECT")
  fi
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

if [ -z "$PROJECT" ]; then
  PROJECT="$(basename "$ROOT_DIR" | tr '[:upper:]' '[:lower:]')"
fi

PG_CID="$(running_cid postgres)"
[ -n "$PG_CID" ] || die "postgres container is not running in Compose project '$PROJECT'. Start the stack or pass -p <project>."
QDRANT_CID="$(running_cid qdrant)"
[ -n "$QDRANT_CID" ] || die "qdrant container is not running in Compose project '$PROJECT'."

if [ "$SKIP_TYPESENSE" -eq 0 ]; then
  TS_CID="$(running_cid typesense)"
  [ -n "$TS_CID" ] || die "typesense container is not running in Compose project '$PROJECT' (or pass --skip-typesense)."
else
  TS_CID=""
fi

if [ "$SKIP_REDIS" -eq 0 ]; then
  REDIS_CID="$(running_cid redis)"
  [ -n "$REDIS_CID" ] || die "redis container is not running in Compose project '$PROJECT' (or pass --skip-redis)."
else
  REDIS_CID=""
fi

COMPOSE_NET="$(inspect_network "$QDRANT_CID")"
[ -n "$COMPOSE_NET" ] || die "Could not determine Docker network for project '$PROJECT'"

PQ_CID="$(service_cid pinecone-qdrant)"
LLM_CID="$(service_cid llm-shim)"
SCHED_CID="$(service_cid scheduler)"
if [ -z "$SCHED_CID" ]; then
  SCHED_CID="$(service_cid omi-backend)"
fi
[ -n "$SCHED_CID" ] || die "Could not locate scheduler or omi-backend container to access omi_state volume"
[ -n "$LLM_CID" ] || die "Could not locate llm-shim container to access llm_shim_files volume"

HELPER_IMG="omi-selfhost-pinecone-qdrant:local"
if [ -n "$PQ_CID" ]; then
  HELPER_IMG="$(inspect_image "$PQ_CID")"
elif [ -n "$LLM_CID" ]; then
  HELPER_IMG="$(inspect_image "$LLM_CID")"
fi

PG_USER="$(inspect_env "$PG_CID" POSTGRES_USER omi)"
PG_DB="$(inspect_env "$PG_CID" POSTGRES_DB omi)"
EMBED_DIMS=""
PINECONE_INDEX_NAME=""
if [ -n "$PQ_CID" ]; then
  EMBED_DIMS="$(inspect_env "$PQ_CID" EMBED_DIMS 768)"
  PINECONE_INDEX_NAME="$(inspect_env "$PQ_CID" PINECONE_INDEX_NAME omi-local)"
fi

TIMESTAMP_UTC="$(date -u +%Y%m%dT%H%M%SZ)"
if [ -z "$OUTPUT_DIR" ]; then
  OUTPUT_DIR="$ROOT_DIR/backups/omi-backup-$TIMESTAMP_UTC"
fi

ABS_OUTPUT="$(python3 -c 'import os, sys; print(os.path.abspath(sys.argv[1]))' "$OUTPUT_DIR")"
[ ! -e "$ABS_OUTPUT" ] || die "Output path already exists: $ABS_OUTPUT"
if [ "$ARCHIVE" -eq 1 ]; then
  [ ! -e "${ABS_OUTPUT}.tar.gz" ] || die "Archive path already exists: ${ABS_OUTPUT}.tar.gz"
fi

PARENT_DIR="$(dirname "$ABS_OUTPUT")"
mkdir -p "$PARENT_DIR"
STAGE_DIR="${ABS_OUTPUT}.inprogress.$$"
cleanup() {
  if [ -n "$STAGE_DIR" ] && [ -d "$STAGE_DIR" ]; then
    rm -rf "$STAGE_DIR"
  fi
}
trap cleanup EXIT

mkdir -p "$STAGE_DIR/postgres" "$STAGE_DIR/qdrant" "$STAGE_DIR/typesense" "$STAGE_DIR/redis" "$STAGE_DIR/volumes"
chmod 700 "$STAGE_DIR"

log "Starting backup for project=$PROJECT -> $ABS_OUTPUT"

# 1. Postgres / Kor (consistent pg_dump custom format)
log "Backing up Postgres/Kor (db=$PG_DB, user=$PG_USER)..."
docker exec "$PG_CID" pg_dump -U "$PG_USER" -d "$PG_DB" -Fc --no-owner --no-privileges \
  > "$STAGE_DIR/postgres/kor.dump"
docker exec -i "$PG_CID" pg_restore --list < "$STAGE_DIR/postgres/kor.dump" >/dev/null
PG_DOC_COUNT="$(docker exec "$PG_CID" psql -U "$PG_USER" -d "$PG_DB" -Atc \
  "SELECT CASE WHEN to_regclass('public.documents') IS NOT NULL THEN (SELECT count(*) FROM documents) ELSE -1 END" \
  2>/dev/null | tr -d '[:space:]' || echo "-1")"
log "Postgres/Kor dump verified (documents=$PG_DOC_COUNT)"

# 2. Qdrant (native consistent snapshots per collection)
log "Backing up Qdrant collections..."
QDRANT_META_JSON="$(docker run --rm -i --network "$COMPOSE_NET" --entrypoint python3 "$HELPER_IMG" - <<'PY'
import json, urllib.request
base = "http://qdrant:6333"
with urllib.request.urlopen(f"{base}/collections", timeout=30) as r:
    cols = [c["name"] for c in (json.load(r).get("result") or {}).get("collections") or []]
out = []
for name in sorted(cols):
    with urllib.request.urlopen(f"{base}/collections/{name}", timeout=30) as r:
        info = json.load(r).get("result") or {}
    out.append({
        "name": name,
        "points_count": int(info.get("points_count") or 0),
        "status": info.get("status"),
    })
print(json.dumps(out, indent=2))
PY
)"
printf '%s\n' "$QDRANT_META_JSON" > "$STAGE_DIR/qdrant/collections.json"

QDRANT_COLS="$(printf '%s' "$QDRANT_META_JSON" | python3 -c 'import json,sys; print("\n".join(c["name"] for c in json.load(sys.stdin)))')"
QDRANT_TOTAL_POINTS=0
if [ -n "$QDRANT_COLS" ]; then
  while IFS= read -r col; do
    [ -n "$col" ] || continue
    log "  Qdrant snapshot: $col"
    docker run --rm -i --network "$COMPOSE_NET" --entrypoint python3 "$HELPER_IMG" - "$col" \
      > "$STAGE_DIR/qdrant/${col}.snapshot" <<'PY'
import json, sys, urllib.parse, urllib.request

col = sys.argv[1]
base = "http://qdrant:6333"
enc = urllib.parse.quote(col, safe="")
req = urllib.request.Request(f"{base}/collections/{enc}/snapshots?wait=true", method="POST")
with urllib.request.urlopen(req, timeout=300) as r:
    snap_name = (json.load(r).get("result") or {})["name"]

snap_enc = urllib.parse.quote(snap_name, safe="")
try:
    with urllib.request.urlopen(f"{base}/collections/{enc}/snapshots/{snap_enc}", timeout=600) as r:
        while True:
            chunk = r.read(1024 * 1024)
            if not chunk:
                break
            sys.stdout.buffer.write(chunk)
    sys.stdout.buffer.flush()
finally:
    del_req = urllib.request.Request(
        f"{base}/collections/{enc}/snapshots/{snap_enc}?wait=true",
        method="DELETE",
    )
    try:
        with urllib.request.urlopen(del_req, timeout=120):
            pass
    except Exception:
        pass
PY
    [ -s "$STAGE_DIR/qdrant/${col}.snapshot" ] || die "Qdrant snapshot for '$col' is empty"
  done <<< "$QDRANT_COLS"
  QDRANT_TOTAL_POINTS="$(printf '%s' "$QDRANT_META_JSON" | python3 -c 'import json,sys; print(sum(c["points_count"] for c in json.load(sys.stdin)))')"
fi
log "Qdrant backup verified (total_points=$QDRANT_TOTAL_POINTS)"

# 3. Typesense (consistent RocksDB snapshot via /operations/snapshot)
TYPESENSE_COLLECTIONS_JSON="[]"
if [ "$SKIP_TYPESENSE" -eq 0 ]; then
  log "Backing up Typesense..."
  TS_API_KEY="$(inspect_typesense_api_key "$TS_CID")"
  [ -n "$TS_API_KEY" ] || die "Could not read TYPESENSE_API_KEY from running typesense container"

  TS_SNAP_PATH="/tmp/omi-ts-snapshot-$$"
  TYPESENSE_COLLECTIONS_JSON="$(TYPESENSE_API_KEY="$TS_API_KEY" docker run --rm -i \
    --network "$COMPOSE_NET" \
    -e TYPESENSE_API_KEY \
    --entrypoint python3 "$HELPER_IMG" - "$TS_SNAP_PATH" <<'PY'
import json, os, sys, urllib.parse, urllib.request

snap_path = sys.argv[1]
headers = {"X-TYPESENSE-API-KEY": os.environ["TYPESENSE_API_KEY"]}
base = "http://typesense:8108"

req_cols = urllib.request.Request(f"{base}/collections", headers=headers)
with urllib.request.urlopen(req_cols, timeout=30) as r:
    cols = json.load(r)

qs = urllib.parse.urlencode({"snapshot_path": snap_path})
req_snap = urllib.request.Request(f"{base}/operations/snapshot?{qs}", headers=headers, method="POST")
with urllib.request.urlopen(req_snap, timeout=300) as r:
    snap_res = json.load(r)
if not snap_res.get("success"):
    raise SystemExit(f"Typesense snapshot failed: {snap_res}")

summary = [
    {"name": c["name"], "num_documents": int(c.get("num_documents") or 0)}
    for c in sorted(cols, key=lambda x: x["name"])
]
print(json.dumps(summary, indent=2))
PY
  )"
  printf '%s\n' "$TYPESENSE_COLLECTIONS_JSON" > "$STAGE_DIR/typesense/collections.json"

  docker exec "$TS_CID" sh -c "tar -C '$TS_SNAP_PATH' -czf - . && rm -rf '$TS_SNAP_PATH'" \
    > "$STAGE_DIR/typesense/snapshot.tar.gz"
  tar -tzf "$STAGE_DIR/typesense/snapshot.tar.gz" >/dev/null
  TS_DOC_TOTAL="$(printf '%s' "$TYPESENSE_COLLECTIONS_JSON" | python3 -c 'import json,sys; print(sum(c["num_documents"] for c in json.load(sys.stdin)))')"
  log "Typesense backup verified (documents=$TS_DOC_TOTAL)"
else
  log "Skipping Typesense (--skip-typesense)"
  rmdir "$STAGE_DIR/typesense"
fi

# 4. Redis (consistent RDB snapshot verified via redis-check-rdb)
REDIS_INCLUDED="false"
if [ "$SKIP_REDIS" -eq 0 ]; then
  log "Backing up Redis..."
  docker exec "$REDIS_CID" sh -c \
    'tmp="/tmp/omi-backup-$$.rdb"; trap "rm -f \"$tmp\"" EXIT; redis-cli --rdb "$tmp" >&2 && redis-check-rdb "$tmp" >&2 && cat "$tmp"' \
    > "$STAGE_DIR/redis/dump.rdb" 2>"$STAGE_DIR/redis/check.log" || {
      cat "$STAGE_DIR/redis/check.log" >&2
      die "Redis RDB backup failed"
    }
  rm -f "$STAGE_DIR/redis/check.log"
  [ -s "$STAGE_DIR/redis/dump.rdb" ] || die "Redis dump.rdb is empty"
  REDIS_INCLUDED="true"
  log "Redis RDB backup verified"
else
  log "Skipping Redis (--skip-redis)"
  rmdir "$STAGE_DIR/redis"
fi

# 5. Local audio & state volume (omi_state -> /data/omi-state)
log "Backing up omi_state volume (audio & local state)..."
docker run --rm --user 0:0 --volumes-from "${SCHED_CID}:ro" --entrypoint sh "$HELPER_IMG" -c \
  'tar --numeric-owner -C /data/omi-state -czf - .' \
  > "$STAGE_DIR/volumes/omi_state.tar.gz"
tar -tzf "$STAGE_DIR/volumes/omi_state.tar.gz" >/dev/null
docker run --rm -i --user 0:0 --volumes-from "${SCHED_CID}:ro" --entrypoint python3 "$HELPER_IMG" - \
  > "$STAGE_DIR/volumes/omi_state.sha256" <<'PY'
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
OMI_STATE_FILES="$(wc -l < "$STAGE_DIR/volumes/omi_state.sha256" | tr -d '[:space:]')"
log "omi_state backup verified (files=$OMI_STATE_FILES)"

# 6. Uploaded chat files volume (llm_shim_files -> /data/files)
log "Backing up llm_shim_files volume..."
docker run --rm --user 0:0 --volumes-from "${LLM_CID}:ro" --entrypoint sh "$HELPER_IMG" -c \
  'tar --numeric-owner -C /data/files -czf - .' \
  > "$STAGE_DIR/volumes/llm_shim_files.tar.gz"
tar -tzf "$STAGE_DIR/volumes/llm_shim_files.tar.gz" >/dev/null
docker run --rm -i --user 0:0 --volumes-from "${LLM_CID}:ro" --entrypoint python3 "$HELPER_IMG" - \
  > "$STAGE_DIR/volumes/llm_shim_files.sha256" <<'PY'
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
LLM_FILES_COUNT="$(wc -l < "$STAGE_DIR/volumes/llm_shim_files.sha256" | tr -d '[:space:]')"
log "llm_shim_files backup verified (files=$LLM_FILES_COUNT)"

# Optional .env copy (explicit opt-in only)
ENV_INCLUDED="false"
if [ "$INCLUDE_ENV" -eq 1 ]; then
  if [ -f "$ROOT_DIR/.env" ]; then
    mkdir -p "$STAGE_DIR/config"
    chmod 700 "$STAGE_DIR/config"
    cp "$ROOT_DIR/.env" "$STAGE_DIR/config/.env"
    chmod 600 "$STAGE_DIR/config/.env"
    ENV_INCLUDED="true"
    log "Included .env in config/.env (chmod 600) — encrypt this backup before off-host transfer"
  else
    log "Warning: --include-env requested, but $ROOT_DIR/.env does not exist"
  fi
fi

GIT_SHA="$(git -C "$ROOT_DIR" rev-parse --short HEAD 2>/dev/null || echo "unknown")"

# 7. Write manifest.json and SHA256SUMS
python3 - "$STAGE_DIR" "$TIMESTAMP_UTC" "$PROJECT" "$GIT_SHA" "$PG_DB" "$PG_DOC_COUNT" \
  "$EMBED_DIMS" "$PINECONE_INDEX_NAME" "$OMI_STATE_FILES" "$LLM_FILES_COUNT" \
  "$REDIS_INCLUDED" "$ENV_INCLUDED" "$SKIP_TYPESENSE" <<'PY'
import hashlib, json, os, sys

(
    stage_dir,
    ts_utc,
    project,
    git_sha,
    pg_db,
    pg_docs,
    embed_dims,
    pinecone_index,
    omi_state_files,
    llm_files_count,
    redis_included,
    env_included,
    skip_typesense,
) = sys.argv[1:]

with open(os.path.join(stage_dir, "qdrant", "collections.json"), "r", encoding="utf-8") as fh:
    qdrant_cols = json.load(fh)

ts_cols = []
ts_meta_path = os.path.join(stage_dir, "typesense", "collections.json")
if os.path.isfile(ts_meta_path):
    with open(ts_meta_path, "r", encoding="utf-8") as fh:
        ts_cols = json.load(fh)

manifest = {
    "format_version": 1,
    "created_at_utc": ts_utc,
    "project": project,
    "git_sha": git_sha,
    "config": {
        "postgres_db": pg_db,
        "embed_dims": int(embed_dims) if embed_dims.isdigit() else embed_dims,
        "pinecone_index_name": pinecone_index,
    },
    "stores": {
        "postgres": {
            "dump": "postgres/kor.dump",
            "documents_count": int(pg_docs),
        },
        "qdrant": {
            "collections": qdrant_cols,
        },
        "typesense": {
            "included": skip_typesense == "0",
            "snapshot": "typesense/snapshot.tar.gz" if skip_typesense == "0" else None,
            "collections": ts_cols,
        },
        "redis": {
            "included": redis_included == "true",
            "rdb": "redis/dump.rdb" if redis_included == "true" else None,
        },
        "omi_state": {
            "archive": "volumes/omi_state.tar.gz",
            "checksums": "volumes/omi_state.sha256",
            "file_count": int(omi_state_files),
        },
        "llm_shim_files": {
            "archive": "volumes/llm_shim_files.tar.gz",
            "checksums": "volumes/llm_shim_files.sha256",
            "file_count": int(llm_files_count),
        },
        "env_included": env_included == "true",
    },
}

manifest_path = os.path.join(stage_dir, "manifest.json")
with open(manifest_path, "w", encoding="utf-8") as fh:
    json.dump(manifest, fh, indent=2, sort_keys=True)
    fh.write("\n")

sums = []
for cur, dirs, files in os.walk(stage_dir):
    dirs.sort()
    files.sort()
    for name in files:
        full = os.path.join(cur, name)
        rel = os.path.relpath(full, stage_dir)
        if rel == "SHA256SUMS":
            continue
        h = hashlib.sha256()
        with open(full, "rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                h.update(chunk)
        sums.append((h.hexdigest(), rel))

with open(os.path.join(stage_dir, "SHA256SUMS"), "w", encoding="utf-8") as fh:
    for digest, rel in sorted(sums, key=lambda x: x[1]):
        fh.write(f"{digest}  {rel}\n")
PY

if [ "$ARCHIVE" -eq 1 ]; then
  ARCHIVE_PATH="${ABS_OUTPUT}.tar.gz"
  ARCHIVE_TMP="${ARCHIVE_PATH}.inprogress.$$"
  BACKUP_NAME="$(basename "$ABS_OUTPUT")"
  mv "$STAGE_DIR" "$ABS_OUTPUT"
  STAGE_DIR="$ABS_OUTPUT"
  tar -C "$PARENT_DIR" -czf "$ARCHIVE_TMP" "$BACKUP_NAME"
  mv "$ARCHIVE_TMP" "$ARCHIVE_PATH"
  rm -rf "$ABS_OUTPUT"
  STAGE_DIR=""
  chmod 600 "$ARCHIVE_PATH"
  log "Backup complete: $ARCHIVE_PATH"
else
  mv "$STAGE_DIR" "$ABS_OUTPUT"
  STAGE_DIR=""
  log "Backup complete: $ABS_OUTPUT"
fi

if [ "$ENV_INCLUDED" = "false" ]; then
  log "Reminder: .env was not copied. Keep OMI_ENCRYPTION_SECRET and OMI_AUTH_JWT_SECRET backed up separately."
fi
