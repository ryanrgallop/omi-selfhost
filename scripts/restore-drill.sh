#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

usage() {
  cat <<'EOF'
Usage: scripts/restore-drill.sh [options]

Run an automated end-to-end backup -> clean-volume restore drill against an
isolated omi-selfhost Compose stack (using the built-in mock LLM overlay).

Proves byte-for-byte preservation across a full `docker compose down -v` wipe:
  - Native auth account (login after restore)
  - Conversations (Kor/Postgres + /v1/conversations API)
  - Memories (Kor/Postgres + /v3/memories API + live vector search)
  - Embeddings (Qdrant collections, point IDs, float vectors, payloads)
  - Search index (Typesense collections, documents, live search)
  - Audio & storage files (/data/omi-state/storage byte-for-byte SHA-256)
  - Uploaded chat files (/data/files byte-for-byte SHA-256)
  - Redis state (RDB -> AOF recovery)

Options:
  -p, --project NAME   Compose project name (default: $COMPOSE_PROJECT_NAME or omi-drill-<rand>)
      --build          Pass --build when starting the initial stack
      --keep           Keep the restored stack and temp backup artifacts for inspection
  -h, --help           Show this help message
EOF
}

log() {
  printf '[omi-drill %s] %s\n' "$(date -u +%FT%TZ)" "$*"
}

die() {
  printf '[omi-drill ERROR] %s\n' "$*" >&2
  exit 1
}

PROJECT="${COMPOSE_PROJECT_NAME:-}"
DO_BUILD=0
KEEP=0

while [ "$#" -gt 0 ]; do
  case "$1" in
    -p|--project)
      [ "$#" -ge 2 ] || die "Missing argument for $1"
      PROJECT="$2"
      shift 2
      ;;
    --build)
      DO_BUILD=1
      shift
      ;;
    --keep)
      KEEP=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      die "Unknown option: $1"
      ;;
  esac
done

command -v docker >/dev/null 2>&1 || die "docker CLI is required"
command -v python3 >/dev/null 2>&1 || die "python3 is required"

if [ -z "$PROJECT" ]; then
  RAND_HEX="$(python3 -c 'import uuid; print(uuid.uuid4().hex[:6])')"
  PROJECT="omi-drill-${RAND_HEX}"
else
  PROJECT="$(printf '%s' "$PROJECT" | tr '[:upper:]' '[:lower:]')"
fi

BACKEND_PORT="${OMI_BACKEND_PORT:-}"
if [ -z "$BACKEND_PORT" ]; then
  BACKEND_PORT="$(python3 - <<'PY'
import socket
with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
    s.bind(("127.0.0.1", 0))
    print(s.getsockname()[1])
PY
)"
fi

export COMPOSE_PROJECT_NAME="$PROJECT"
export OMI_BACKEND_PORT="$BACKEND_PORT"
export OMI_PUBLIC_URL="http://localhost:${BACKEND_PORT}"

eval "$(
  python3 - "$ROOT_DIR/.env" <<'PY'
import os, secrets, shlex, sys
from pathlib import Path

dotenv = {}
env_path = Path(sys.argv[1])
if env_path.is_file():
    for raw in env_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        dotenv[k.strip()] = v.strip().strip('"').strip("'")

for key, nbytes in (
    ("OMI_ENCRYPTION_SECRET", 32),
    ("OMI_AUTH_JWT_SECRET", 32),
    ("POSTGRES_PASSWORD", 24),
    ("TYPESENSE_API_KEY", 24),
):
    val = (os.environ.get(key) or dotenv.get(key) or "").strip()
    low = val.lower()
    needs_gen = (
        not val
        or low.startswith(("change-me", "changeme"))
        or (key in ("OMI_ENCRYPTION_SECRET", "OMI_AUTH_JWT_SECRET") and len(val) < 32)
    )
    if needs_gen:
        val = secrets.token_hex(nbytes)
    print(f"export {key}={shlex.quote(val)}")
PY
)"

MAIN_COMPOSE="$ROOT_DIR/docker-compose.yml"
MOCK_COMPOSE="$ROOT_DIR/tests/e2e/docker-compose.mock-llm.yml"

compose() {
  docker compose -p "$PROJECT" -f "$MAIN_COMPOSE" -f "$MOCK_COMPOSE" "$@"
}

WORK_TMP="$(mktemp -d)"
chmod 700 "$WORK_TMP"
BACKUP_PREFIX="$WORK_TMP/drill-backup"
BACKUP_ARCHIVE="${BACKUP_PREFIX}.tar.gz"
CREDS_JSON="$WORK_TMP/creds.json"
BEFORE_JSON="$WORK_TMP/before.json"
AFTER_JSON="$WORK_TMP/after.json"
HELPER_PY="$WORK_TMP/drill_helper.py"

cleanup() {
  local rc=$?
  if [ "$KEEP" -eq 0 ]; then
    log "Tearing down isolated drill stack: project=$PROJECT"
    compose down -v --remove-orphans >/dev/null 2>&1 || true
    rm -rf "$WORK_TMP"
  else
    log "Keeping drill stack (project=$PROJECT) and artifacts ($WORK_TMP)"
  fi
  exit "$rc"
}
trap cleanup EXIT

cat > "$HELPER_PY" <<'PY'
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Set, Tuple

import httpx

sys.path.insert(0, "/tmp/e2e")
import audio_synth  # noqa: E402


BACKEND_URL = "http://omi-backend:8080"
TTS_URL = "http://tts-kokoro:8095"
QDRANT_URL = "http://qdrant:6333"
TYPESENSE_URL = "http://typesense:8108"
LLM_SHIM_URL = "http://llm-shim:8085"
PINECONE_INDEX = os.getenv("PINECONE_INDEX_NAME", "omi-local")
TYPESENSE_API_KEY = os.getenv("TYPESENSE_API_KEY", "change-me-typesense-key")
STORAGE_ROOT = Path(os.getenv("OMI_LOCAL_STORAGE_ROOT", "/data/omi-state/storage"))


def _sha256_json(obj: Any) -> str:
    raw = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _trigger_memory_maintenance(uid: str) -> None:
    if "/opt/scheduler" not in sys.path and Path("/opt/scheduler").is_dir():
        sys.path.insert(0, "/opt/scheduler")
    if "/app" not in sys.path and Path("/app").is_dir():
        sys.path.insert(0, "/app")
    import scheduler as sched_mod

    sched_mod._init_backend_runtime()
    sched_mod.run_memory_maintenance_once([uid])


def _qdrant_uid_count(uid: str) -> int:
    r = httpx.post(
        f"{QDRANT_URL}/collections/{PINECONE_INDEX}/points/count",
        json={"exact": True, "filter": {"must": [{"key": "md.uid", "match": {"value": uid}}]}},
        timeout=30.0,
    )
    if r.status_code == 404:
        return 0
    r.raise_for_status()
    return int((r.json().get("result") or {}).get("count") or 0)


def _poll_conversation(client: httpx.Client, headers: Dict[str, str], cid: str, timeout_s: float = 180.0) -> Dict[str, Any]:
    deadline = time.monotonic() + timeout_s
    last: Dict[str, Any] = {}
    while time.monotonic() < deadline:
        r = client.get(f"/v1/conversations/{cid}", headers=headers, timeout=60.0)
        if r.status_code == 200:
            last = r.json()
            if last.get("status") in ("completed", "failed"):
                return last
        time.sleep(2.0)
    raise AssertionError(f"Conversation {cid} did not complete in {timeout_s:.0f}s: {last.get('status')!r}")


def _upload_sync_wal(client: httpx.Client, headers: Dict[str, str], filename: str, body: bytes) -> Tuple[List[str], Dict[str, Any]]:
    sync_headers = {**headers, "X-Device-Id-Hash": "restore-drill-device"}
    r = client.post(
        "/v2/sync-local-files",
        headers=sync_headers,
        files=[("files", (filename, body, "application/octet-stream"))],
        timeout=300.0,
    )
    assert r.status_code in (200, 202), f"POST /v2/sync-local-files -> {r.status_code} {r.text[:300]}"
    result = r.json()
    if r.status_code == 202:
        job_id = result["job_id"]
        deadline = time.monotonic() + 240.0
        while time.monotonic() < deadline:
            time.sleep(2.0)
            poll = client.get(f"/v2/sync-local-files/{job_id}", headers=sync_headers, timeout=60.0)
            assert poll.status_code == 200, f"GET /v2/sync-local-files/{job_id} -> {poll.status_code}"
            result = poll.json()
            if result.get("status") in ("completed", "failed", "partial_failure"):
                break
        assert result.get("status") == "completed", f"sync job failed: {result}"

    res_obj = result.get("result") if isinstance(result.get("result"), dict) else result
    ids: Set[str] = set()
    for key in (
        "new_conversation_ids",
        "updated_conversation_ids",
        "new_memories",
        "updated_memories",
        "conversation_ids",
    ):
        for src in (result, res_obj):
            if isinstance(src, dict) and isinstance(src.get(key), list):
                ids.update(str(x) for x in src[key] if x)
    return sorted(ids), result


def cmd_seed(args: argparse.Namespace) -> None:
    run_id = args.run_id
    email = f"drill-{run_id}@example.com"
    password = f"DrillPass!{run_id}"

    with httpx.Client(base_url=BACKEND_URL, timeout=180.0) as client:
        r = client.post(
            "/v1/auth/register",
            json={"email": email, "password": password, "name": "Restore Drill User"},
        )
        assert r.status_code == 201, f"register failed: {r.status_code} {r.text[:300]}"
        reg = r.json()
        uid = reg["uid"]
        headers = {"Authorization": f"Bearer {reg['access_token']}", "X-App-Platform": "android"}

        assert client.patch("/v1/users/language", headers=headers, json={"language": "en"}).status_code == 200
        assert client.patch(
            "/v1/users/transcription-preferences",
            headers=headers,
            json={"single_language_mode": True},
        ).status_code == 200

        # 1. Upload speech profile WAV (writes real audio file into /data/omi-state/storage)
        enrol_pcm = audio_synth.stitch_utterances(
            TTS_URL,
            [
                ("af_heart", "Hello, this is my voice sample for the automated restore drill."),
                ("af_heart", "I review lighthouse maintenance logs and harbor supply orders every Thursday."),
                ("af_heart", "Backup verification should preserve audio files and transcripts identically."),
            ],
            gap_seconds=0.4,
            lead_silence=0.3,
            tail_silence=0.3,
        )
        enrol_wav = audio_synth.pcm16_to_wav_bytes(enrol_pcm)
        r_sp = client.post(
            "/v3/upload-audio",
            headers=headers,
            files={"file": ("profile.wav", enrol_wav, "audio/wav")},
            timeout=240.0,
        )
        assert r_sp.status_code == 200, f"POST /v3/upload-audio -> {r_sp.status_code} {r_sp.text[:300]}"

        # 2. Upload offline Opus WAL (creates finalized conversation + Typesense doc + audio files)
        conv_pcm = audio_synth.stitch_utterances(
            TTS_URL,
            [
                (
                    "af_heart",
                    "Checking the lighthouse beacon schedule for Thursday night. "
                    "Remember to order spare lantern bulbs from Harbor Supply before the weekend storm.",
                )
            ],
            lead_silence=0.4,
            tail_silence=0.8,
        )
        opus_packets = audio_synth.encode_pcm16_to_opus_packets(conv_pcm)
        wal_body = audio_synth.build_wal_body(opus_packets)
        wal_name = f"audio_omi_opus_16000_1_fs320_{int(time.time()) - 900}.bin"
        cids, sync_res = _upload_sync_wal(client, headers, wal_name, wal_body)
        assert cids, f"No conversation ID returned from /v2/sync-local-files: {sync_res}"
        cid = cids[0]
        conv = _poll_conversation(client, headers, cid)
        assert conv.get("status") == "completed", f"Conversation ended with status={conv.get('status')}"
        if (conv.get("structured") or {}).get("title_provenance") == "server_minimum":
            r_rep = client.post(f"/v1/conversations/{cid}/reprocess", headers=headers, timeout=180.0)
            assert r_rep.status_code == 200, f"reprocess failed: {r_rep.status_code} {r_rep.text[:300]}"
            conv = r_rep.json()

        # 3. Create memories and run canonical memory maintenance so Qdrant has embeddings
        facts = [
            "My sister Emma lives in Portland and works as a nurse.",
            "I play pickleball every Tuesday night at the community courts.",
        ]
        for fact in facts:
            r_m = client.post("/v3/memories", headers=headers, json={"content": fact}, timeout=120.0)
            assert r_m.status_code in (200, 201), f"POST /v3/memories -> {r_m.status_code} {r_m.text[:200]}"

        deadline = time.monotonic() + 90.0
        q_count = 0
        while time.monotonic() < deadline:
            _trigger_memory_maintenance(uid)
            q_count = _qdrant_uid_count(uid)
            if q_count >= len(facts):
                break
            time.sleep(2.0)
        assert q_count >= len(facts), f"Expected >= {len(facts)} Qdrant vectors, got {q_count}"

        # 4. Upload a real document to llm-shim Files API (exercises llm_shim_files volume)
        doc_bytes = b"Restore drill engineering handbook: verify every byte after clean-volume recovery.\n"
        r_file = httpx.post(
            f"{LLM_SHIM_URL}/v1/files",
            headers={"Authorization": "Bearer local"},
            data={"purpose": "assistants"},
            files={"file": ("drill-handbook.txt", doc_bytes, "text/plain")},
            timeout=30.0,
        )
        assert r_file.status_code == 200, f"POST /v1/files -> {r_file.status_code} {r_file.text[:200]}"
        file_id = r_file.json()["id"]

        title = (conv.get("structured") or {}).get("title") or ""
        search_term = max(re.findall(r"[A-Za-z]{4,}", title) or ["lighthouse"], key=len)

    print(
        json.dumps(
            {
                "email": email,
                "password": password,
                "uid": uid,
                "conversation_id": cid,
                "search_term": search_term,
                "file_id": file_id,
            }
        )
    )


def _scroll_all_qdrant_points(collection: str) -> List[Dict[str, Any]]:
    points: List[Dict[str, Any]] = []
    offset: Any = None
    while True:
        body: Dict[str, Any] = {"limit": 256, "with_payload": True, "with_vector": True}
        if offset is not None:
            body["offset"] = offset
        r = httpx.post(f"{QDRANT_URL}/collections/{collection}/points/scroll", json=body, timeout=60.0)
        r.raise_for_status()
        res = r.json().get("result") or {}
        batch = res.get("points") or []
        for p in batch:
            points.append({"id": p["id"], "payload": p.get("payload"), "vector": p.get("vector")})
        offset = res.get("next_page_offset")
        if offset is None or not batch:
            break
    points.sort(key=lambda x: str(x["id"]))
    return points


def _snapshot_storage_files(root: Path) -> Dict[str, Dict[str, Any]]:
    files: Dict[str, Dict[str, Any]] = {}
    if not root.exists():
        return files
    for cur, dirs, names in os.walk(root):
        dirs.sort()
        names.sort()
        for name in names:
            full = Path(cur) / name
            if full.is_symlink():
                continue
            rel = str(full.relative_to(root))
            raw = full.read_bytes()
            files[rel] = {"size": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}
    return files


def cmd_snapshot(args: argparse.Namespace) -> None:
    creds = json.loads(args.creds_json)
    email = creds["email"]
    password = creds["password"]
    search_term = creds["search_term"]

    with httpx.Client(base_url=BACKEND_URL, timeout=120.0) as client:
        r_login = client.post("/v1/auth/login", json={"email": email, "password": password})
        assert r_login.status_code == 200, f"POST /v1/auth/login -> {r_login.status_code} {r_login.text[:300]}"
        login = r_login.json()
        uid = login["uid"]
        assert uid == creds["uid"], f"Login UID mismatch: expected {creds['uid']}, got {uid}"
        headers = {"Authorization": f"Bearer {login['access_token']}", "X-App-Platform": "android"}

        # Conversations via API
        r_convs = client.get("/v1/conversations", headers=headers, params={"limit": 100})
        assert r_convs.status_code == 200, f"GET /v1/conversations -> {r_convs.status_code}"
        convs = sorted(r_convs.json(), key=lambda c: str(c.get("id", "")))
        assert len(convs) >= 1, "Expected >= 1 conversation"

        # Memories via API
        r_mems = client.get("/v3/memories", headers=headers, params={"limit": 100})
        assert r_mems.status_code == 200, f"GET /v3/memories -> {r_mems.status_code}"
        mems_raw = r_mems.json()
        mems = mems_raw.get("memories") if isinstance(mems_raw, dict) else mems_raw
        mems = sorted(mems or [], key=lambda m: str(m.get("id", "")))
        assert len(mems) >= 2, f"Expected >= 2 memories, got {len(mems)}"

        # Live conversation search (Typesense)
        r_cs = client.post(
            "/v1/conversations/search",
            headers=headers,
            json={"query": search_term, "page": 1, "per_page": 20, "include_discarded": False},
        )
        assert r_cs.status_code == 200, f"POST /v1/conversations/search -> {r_cs.status_code}"
        search_hit_ids = sorted(item["id"] for item in (r_cs.json().get("items") or []))
        assert creds["conversation_id"] in search_hit_ids, (
            f"Conversation {creds['conversation_id']} missing from search hits for {search_term!r}: {search_hit_ids}"
        )

        # Live memory vector search (Qdrant)
        r_ms = client.post(
            "/v1/tools/memories/search",
            headers=headers,
            json={"query": "What is Emma's job?", "limit": 3},
        )
        assert r_ms.status_code == 200, f"POST /v1/tools/memories/search -> {r_ms.status_code}"
        mem_search_text = (r_ms.json() or {}).get("result_text", "")
        assert "nurse" in mem_search_text.lower(), f"Memory vector search missing expected hit: {mem_search_text[:200]!r}"

        # Speech profile status
        r_sp = client.get("/v3/speech-profile", headers=headers)
        assert r_sp.status_code == 200 and r_sp.json().get("has_profile") is True, (
            f"Speech profile missing: {r_sp.status_code} {r_sp.text[:200]}"
        )

    # Direct Qdrant full collection + vector + payload dump
    r_qcols = httpx.get(f"{QDRANT_URL}/collections", timeout=30.0)
    r_qcols.raise_for_status()
    q_names = sorted(c["name"] for c in (r_qcols.json().get("result") or {}).get("collections") or [])
    qdrant_dump: Dict[str, List[Dict[str, Any]]] = {}
    qdrant_point_count = 0
    for name in q_names:
        pts = _scroll_all_qdrant_points(name)
        qdrant_dump[name] = pts
        qdrant_point_count += len(pts)
    assert qdrant_point_count >= 2, f"Expected >= 2 Qdrant points, got {qdrant_point_count}"

    # Direct Typesense full collections + exported documents dump
    ts_headers = {"X-TYPESENSE-API-KEY": TYPESENSE_API_KEY}
    r_tscols = httpx.get(f"{TYPESENSE_URL}/collections", headers=ts_headers, timeout=30.0)
    r_tscols.raise_for_status()
    ts_dump: Dict[str, List[Dict[str, Any]]] = {}
    ts_doc_count = 0
    for col in sorted(r_tscols.json(), key=lambda c: c["name"]):
        cname = col["name"]
        r_exp = httpx.get(f"{TYPESENSE_URL}/collections/{cname}/documents/export", headers=ts_headers, timeout=60.0)
        r_exp.raise_for_status()
        docs = [json.loads(line) for line in r_exp.text.splitlines() if line.strip()]
        docs.sort(key=lambda d: str(d.get("id", "")))
        ts_dump[cname] = docs
        ts_doc_count += len(docs)
    assert ts_doc_count >= 1, f"Expected >= 1 Typesense document, got {ts_doc_count}"

    # Storage / audio files byte-for-byte SHA-256 inventory
    storage_files = _snapshot_storage_files(STORAGE_ROOT)
    assert len(storage_files) >= 1, f"Expected >= 1 file under {STORAGE_ROOT}"

    # llm-shim file content verification
    r_fcontent = httpx.get(
        f"{LLM_SHIM_URL}/v1/files/{creds['file_id']}/content",
        headers={"Authorization": "Bearer local"},
        timeout=30.0,
    )
    assert r_fcontent.status_code == 200, f"GET /v1/files/{creds['file_id']}/content -> {r_fcontent.status_code}"
    llm_file_sha256 = hashlib.sha256(r_fcontent.content).hexdigest()

    snapshot = {
        "uid": uid,
        "conversations_count": len(convs),
        "conversations_sha256": _sha256_json(convs),
        "conversations_ids": [c["id"] for c in convs],
        "memories_count": len(mems),
        "memories_sha256": _sha256_json(mems),
        "memories_ids": [m["id"] for m in mems],
        "search_hit_ids": search_hit_ids,
        "qdrant_collections": q_names,
        "qdrant_points_count": qdrant_point_count,
        "qdrant_sha256": _sha256_json(qdrant_dump),
        "typesense_collections": sorted(ts_dump.keys()),
        "typesense_docs_count": ts_doc_count,
        "typesense_sha256": _sha256_json(ts_dump),
        "storage_files_count": len(storage_files),
        "storage_files_sha256": _sha256_json(storage_files),
        "storage_files": storage_files,
        "llm_file_id": creds["file_id"],
        "llm_file_sha256": llm_file_sha256,
    }
    print(json.dumps(snapshot, indent=2, sort_keys=True))


def main() -> int:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_seed = sub.add_parser("seed")
    p_seed.add_argument("--run-id", required=True)
    p_snap = sub.add_parser("snapshot")
    p_snap.add_argument("--creds-json", required=True)
    args = parser.parse_args()
    if args.cmd == "seed":
        cmd_seed(args)
    else:
        cmd_snapshot(args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
PY

run_in_stack() {
  local sched_cid network
  sched_cid="$(compose ps -q scheduler | head -n 1 | tr -d '[:space:]')"
  [ -n "$sched_cid" ] || die "scheduler container not running in project=$PROJECT"
  network="$(docker inspect "$sched_cid" | python3 -c 'import json,sys; print(next(iter(json.load(sys.stdin)[0]["NetworkSettings"]["Networks"].keys())))')"

  local cid
  cid="$(docker create \
    --network "$network" \
    --volumes-from "${sched_cid}:ro" \
    -e PINECONE_INDEX_NAME="${PINECONE_INDEX_NAME:-omi-local}" \
    -e TYPESENSE_API_KEY="$TYPESENSE_API_KEY" \
    -e FIRESTORE_EMULATOR_HOST=kor:6565 \
    -e FIREBASE_PROJECT_ID=demo-omi-selfhost \
    -e GOOGLE_CLOUD_PROJECT=demo-omi-selfhost \
    -e REDIS_DB_HOST=redis \
    -e REDIS_DB_PORT=6379 \
    -e TYPESENSE_HOST=typesense \
    -e TYPESENSE_HOST_PORT=8108 \
    -e TYPESENSE_PROTOCOL=http \
    -e PINECONE_API_KEY=local \
    -e PINECONE_CONTROLLER_HOST=http://pinecone-qdrant:8090 \
    -e OPENAI_BASE_URL=http://llm-shim:8085/v1 \
    -e OPENAI_API_KEY=local \
    -e OMI_LLM_GATEWAY_URL=http://llm-shim:8085 \
    -e OMI_LLM_GATEWAY_FEATURE_MODE=gateway \
    -e OMI_ENV_STAGE=local \
    -e OMI_AUTH_MODE=native \
    -e OMI_AUTH_JWT_SECRET="$OMI_AUTH_JWT_SECRET" \
    -e OMI_HARNESS_STATE_ROOT=/data/omi-state \
    -e OMI_LOCAL_STORAGE_ROOT=/data/omi-state/storage \
    -e OMI_LOCAL_STORAGE_BASE_URL=http://omi-backend:8080/_local/storage \
    -e OMI_LOCAL_STORAGE_ABSOLUTE_NAMES=true \
    -e ENCRYPTION_SECRET="$OMI_ENCRYPTION_SECRET" \
    -e MEMORY_ENABLED=on \
    omi-selfhost-runtime:local \
    python3 /tmp/drill_helper.py "$@")"

  local rc=0
  docker cp "$ROOT_DIR/tests/e2e" "${cid}:/tmp/e2e" >/dev/null
  docker cp "$HELPER_PY" "${cid}:/tmp/drill_helper.py" >/dev/null
  docker start -a "$cid" || rc=$?
  docker rm -f "$cid" >/dev/null 2>&1 || true
  return "$rc"
}

log "Starting clean isolated stack: project=$PROJECT port=$BACKEND_PORT"
compose down -v --remove-orphans >/dev/null 2>&1 || true
compose build mock-llm >/dev/null
UP_ARGS=(up -d --wait)
if [ "$DO_BUILD" -eq 1 ]; then
  UP_ARGS+=(--build)
fi
compose "${UP_ARGS[@]}"

RUN_ID="$(python3 -c 'import uuid; print(uuid.uuid4().hex[:8])')"
REDIS_PROBE_VAL="drill-redis-${RUN_ID}"

log "Seeding real conversations, memories, embeddings, audio files, chat file, and Redis state..."
run_in_stack seed --run-id "$RUN_ID" > "$CREDS_JSON"
compose exec -T redis redis-cli SET "omi:restore-drill:${RUN_ID}" "$REDIS_PROBE_VAL" >/dev/null

log "Capturing pre-backup byte-level snapshot..."
CREDS_CONTENT="$(cat "$CREDS_JSON")"
run_in_stack snapshot --creds-json "$CREDS_CONTENT" > "$BEFORE_JSON"
BEFORE_REDIS="$(compose exec -T redis redis-cli GET "omi:restore-drill:${RUN_ID}" | tr -d '\r\n')"
[ "$BEFORE_REDIS" = "$REDIS_PROBE_VAL" ] || die "Redis probe seed failed"

log "Running scripts/backup.sh --archive..."
"$ROOT_DIR/scripts/backup.sh" \
  -p "$PROJECT" \
  -f "$MAIN_COMPOSE" \
  -f "$MOCK_COMPOSE" \
  --archive \
  -o "$BACKUP_PREFIX"

log "Verifying backup archive with scripts/restore.sh --verify-only..."
"$ROOT_DIR/scripts/restore.sh" --verify-only "$BACKUP_ARCHIVE"

log "Wiping entire stack and ALL volumes (docker compose down -v)..."
compose down -v --remove-orphans
LEFTOVER_VOLS="$(docker volume ls -q --filter "label=com.docker.compose.project=$PROJECT")"
[ -z "$LEFTOVER_VOLS" ] || die "Volumes still existed after down -v: $LEFTOVER_VOLS"

log "Restoring archive into clean empty volumes via scripts/restore.sh --yes..."
"$ROOT_DIR/scripts/restore.sh" \
  -p "$PROJECT" \
  -f "$MAIN_COMPOSE" \
  -f "$MOCK_COMPOSE" \
  --yes \
  "$BACKUP_ARCHIVE"

log "Capturing post-restore byte-level snapshot..."
run_in_stack snapshot --creds-json "$CREDS_CONTENT" > "$AFTER_JSON"
AFTER_REDIS="$(compose exec -T redis redis-cli GET "omi:restore-drill:${RUN_ID}" | tr -d '\r\n')"

log "Comparing pre-backup vs post-restore snapshots byte-for-byte..."
python3 - "$BEFORE_JSON" "$AFTER_JSON" "$BEFORE_REDIS" "$AFTER_REDIS" <<'PY'
import json, sys

before = json.load(open(sys.argv[1], "r", encoding="utf-8"))
after = json.load(open(sys.argv[2], "r", encoding="utf-8"))
before_redis, after_redis = sys.argv[3], sys.argv[4]

checks = [
    ("auth_uid", before["uid"], after["uid"]),
    ("conversations_count", before["conversations_count"], after["conversations_count"]),
    ("conversations_sha256", before["conversations_sha256"], after["conversations_sha256"]),
    ("memories_count", before["memories_count"], after["memories_count"]),
    ("memories_sha256", before["memories_sha256"], after["memories_sha256"]),
    ("qdrant_points_count", before["qdrant_points_count"], after["qdrant_points_count"]),
    ("qdrant_sha256", before["qdrant_sha256"], after["qdrant_sha256"]),
    ("typesense_docs_count", before["typesense_docs_count"], after["typesense_docs_count"]),
    ("typesense_sha256", before["typesense_sha256"], after["typesense_sha256"]),
    ("search_hit_ids", before["search_hit_ids"], after["search_hit_ids"]),
    ("storage_files_count", before["storage_files_count"], after["storage_files_count"]),
    ("storage_files_sha256", before["storage_files_sha256"], after["storage_files_sha256"]),
    ("llm_file_sha256", before["llm_file_sha256"], after["llm_file_sha256"]),
    ("redis_probe", before_redis, after_redis),
]

failures = []
print("\n=== RESTORE DRILL BYTE-FOR-BYTE VERIFICATION ===")
for name, exp, act in checks:
    ok = exp == act
    status = "PASS" if ok else "FAIL"
    print(f"  [{status}] {name}: {act}")
    if not ok:
        failures.append((name, exp, act))

if failures:
    print("\nMISMATCHES DETECTED:", file=sys.stderr)
    for name, exp, act in failures:
        print(f"  {name}: before={exp!r} after={act!r}", file=sys.stderr)
    raise SystemExit(1)

print(
    f"\nRESTORE DRILL PASSED ({len(checks)}/{len(checks)} checks identical byte-for-byte: "
    f"{after['conversations_count']} conversation(s), {after['memories_count']} memories, "
    f"{after['qdrant_points_count']} Qdrant vectors, {after['typesense_docs_count']} Typesense docs, "
    f"{after['storage_files_count']} storage/audio files, 1 uploaded chat file, Redis RDB->AOF)."
)
PY
