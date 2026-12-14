# Operations Guide

Backup, restore, restore-drill, and upgrade procedures for `omi-selfhost`.

## Persistent Volumes Inventory

| Compose volume | Mounted at | Contents | Included in backup |
| --- | --- | --- | --- |
| `postgres_data` | `postgres:/var/lib/postgresql/data` | Kor/Firestore documents (users, auth accounts, conversations, transcripts, memories, tasks, daily summaries) and composite indexes | Yes (`pg_dump -Fc`) |
| `qdrant_data` | `qdrant:/qdrant/storage` | Vector embeddings and payloads (`omi-local` or `PINECONE_INDEX_NAME`) | Yes (Qdrant snapshot API) |
| `typesense_data` | `typesense:/data` | Conversation full-text search collections | Yes (Typesense snapshot API) |
| `redis_data` | `redis:/data` | Sync jobs, locks, session state | Yes (RDB snapshot, restored to AOF) |
| `omi_state` | `omi-backend`, `omi-pusher`, `omi-finalizer`, `scheduler` at `/data/omi-state` | Local audio buckets (`storage/`), speech profiles, offline sync payloads, scheduler state | Yes (`tar.gz` + per-file SHA-256) |
| `llm_shim_files` | `llm-shim:/data/files` | Uploaded chat document attachments (PDF/DOCX/TXT/MD) | Yes (`tar.gz` + per-file SHA-256) |
| `kokoro_cache` | `tts-kokoro:/data/kokoro-cache` | Downloaded Kokoro TTS weights | No (re-downloaded automatically) |
| `speech_hf_cache` | `speech:/data/hf-cache` | Downloaded STT / speaker-embedding / LID weights | No (re-downloaded automatically) |

## Secrets and `.env`

Encrypted user data stored in Postgres/Kor cannot be decrypted without the original `OMI_ENCRYPTION_SECRET`, and existing mobile/API tokens require `OMI_AUTH_JWT_SECRET`.

By default, `scripts/backup.sh` **does not** copy `.env` into the backup directory so plaintext credentials are not accidentally synced to unencrypted destinations. Store `.env` separately in a password manager or encrypted vault.

If your backup destination is already encrypted (for example, an encrypted `restic` or `borg` repository), you may pass `--include-env` to copy `.env` into `config/.env` with `0600` permissions.

## Taking a Consistent Backup

`scripts/backup.sh` uses each engine's native point-in-time snapshot mechanism rather than copying live database files:

```bash
# Directory backup under ./backups/omi-backup-<UTC>/
./scripts/backup.sh

# Single compressed archive under ./backups/omi-backup-<UTC>.tar.gz
./scripts/backup.sh --archive

# Custom destination and Compose project name
./scripts/backup.sh -p my-omi -o /path/to/backup-2026-01-01 --archive
```

What each backup contains:

```text
omi-backup-<UTC>/
  manifest.json              # format_version, timestamp, project, counts, non-secret config
  SHA256SUMS                 # SHA-256 checksum of every artifact in the backup
  postgres/kor.dump          # pg_dump -Fc (verified with pg_restore --list)
  qdrant/collections.json    # collection list and point counts
  qdrant/<name>.snapshot     # Qdrant native collection snapshot(s)
  typesense/collections.json # collection list and document counts
  typesense/snapshot.tar.gz  # Typesense /operations/snapshot atomic checkpoint
  redis/dump.rdb             # redis-cli --rdb (verified with redis-check-rdb)
  volumes/omi_state.tar.gz   # /data/omi-state archive
  volumes/omi_state.sha256   # per-file SHA-256 inventory of /data/omi-state
  volumes/llm_shim_files.tar.gz
  volumes/llm_shim_files.sha256
```

### Scheduling and Off-Host Backups

Run `scripts/backup.sh` from `cron`, `systemd`, or `launchd` and forward the output directory to an encrypted off-host repository (`restic`, `borg`, or `rclone` with crypt). Example daily cron job (at 03:15 UTC):

```cron
15 3 * * * cd /path/to/omi-selfhost && ./scripts/backup.sh --archive -o ./backups/daily-$(date -u +\%F) >> ./backups/backup.log 2>&1
```

Prune old local archives on your preferred retention schedule after verifying they have synced off-host.

## Verifying and Restoring a Backup

### Verify Integrity Without Modifying the Stack

```bash
./scripts/restore.sh --verify-only ./backups/omi-backup-<UTC>.tar.gz
```

This checks `manifest.json`, every file listed in `SHA256SUMS`, `pg_restore --list`, `redis-check-rdb`, and tar archive readability without touching any running container or volume.

### Restore In-Place or Onto a Clean Host

On a new host, copy `.env` into the repository root first (preserving `OMI_ENCRYPTION_SECRET`, `OMI_AUTH_JWT_SECRET`, `EMBED_DIMS`, and `PINECONE_INDEX_NAME`), build or pull the images, and run:

```bash
./scripts/restore.sh ./backups/omi-backup-<UTC>.tar.gz
```

For non-interactive automation, pass `--yes`:

```bash
./scripts/restore.sh -p my-omi --yes ./backups/omi-backup-<UTC>.tar.gz
```

What `scripts/restore.sh` does:

1. Verifies `manifest.json` and every SHA-256 entry in `SHA256SUMS` before stopping any service.
2. Stops writer and application services (`omi-backend`, `omi-pusher`, `omi-finalizer`, `scheduler`, `llm-shim`, `pinecone-qdrant`, `kor`).
3. Drops and recreates the Postgres database, restores `postgres/kor.dump` via `pg_restore --exit-on-error`, and checks the `documents` row count.
4. Clears existing Qdrant collections, uploads each `.snapshot` via Qdrant's snapshot upload API, and verifies restored `points_count`.
5. Extracts the Typesense snapshot into `typesense_data`, starts Typesense, and verifies collection document counts.
6. Validates `redis/dump.rdb`, converts it cleanly into an AOF directory (required because Redis runs with `--appendonly yes`), and starts Redis.
7. Restores `omi_state` and `llm_shim_files` with `10001:10001` ownership and verifies every restored file byte-for-byte against `*.sha256`.
8. Runs `docker compose up -d --wait`. On startup, `kor` idempotently checks and applies `firestore.indexes.json`.

Pass `--no-start` if you want to inspect volumes before bringing application containers back online.

## Automated Restore Drill

Run the self-contained restore drill periodically (and before major upgrades) to prove backup and restore integrity end-to-end:

```bash
./scripts/restore-drill.sh
```

The drill:

1. Boots an isolated Compose stack (`omi-drill-<id>` on an ephemeral loopback port) with the built-in mock LLM overlay.
2. Seeds real data through live Omi endpoints: native user registration, speech profile WAV upload, offline Opus audio sync -> finalized conversation, Typesense indexing, memories + Qdrant vector embedding, an uploaded `llm-shim` file, and a Redis key.
3. Records byte-level SHA-256 fingerprints of conversations, memories, Qdrant vectors/payloads, Typesense documents, `/data/omi-state/storage` audio files, `/data/files`, and Redis.
4. Runs `scripts/backup.sh --archive` and `scripts/restore.sh --verify-only`.
5. Wipes all containers and volumes (`docker compose down -v`).
6. Runs `scripts/restore.sh --yes` into clean empty volumes.
7. Logs in with the original credentials and compares every conversation, memory, embedding, Typesense document, audio file, uploaded chat file, and Redis key byte-for-byte against the pre-backup snapshot, then cleans up the drill stack.

Pass `--keep` to leave the restored drill stack running for manual inspection.

## Upgrading and Rolling Back

Pull the target revision of `omi-selfhost`, review release notes for any `.env` changes, and run:

```bash
git pull origin main
./scripts/upgrade.sh --pull
```

What `scripts/upgrade.sh` does:

1. Automatically runs `scripts/backup.sh` into `./backups/pre-upgrade-<UTC>` before changing any container or image (use `--skip-backup` only if you just took a verified backup).
2. With `--pull`, pulls updated registry images (`postgres`, `redis`, `typesense`, `qdrant`).
3. Rebuilds local images (`kor`, `pinecone-qdrant`, `llm-shim`, `tts-kokoro`, `speech`, `omi-backend`, `omi-pusher`, `omi-finalizer`, `scheduler`) unless `--no-build` is specified.
4. Recreates containers cleanly with `docker compose up -d --wait --remove-orphans` and confirms `omi-backend` reaches `healthy`.

Preview planned steps without modifying anything using `--dry-run`:

```bash
./scripts/upgrade.sh --dry-run --pull
```

### Rolling Back an Upgrade

If an upgrade fails or introduces a regression:

```bash
git checkout <previous-commit-or-tag>
docker compose build
./scripts/restore.sh --yes ./backups/pre-upgrade-<UTC>
```

### Major-Version Engine Upgrade Notes

- **PostgreSQL:** `docker-compose.yml` pins `postgres:16-alpine`. Because `scripts/backup.sh` uses logical `pg_dump -Fc`, upgrading to a future PostgreSQL major version is supported cleanly via `backup.sh` -> clean `postgres_data` volume -> `restore.sh`.
- **Qdrant & Typesense:** Native snapshots are compatible across minor/patch releases within the same major series. Check upstream release notes before bumping major versions of `qdrant/qdrant` or `typesense/typesense`.
- **Embeddings (`EMBED_DIMS`):** Do not change `EMBED_MODEL` or `EMBED_DIMS` on an existing Qdrant volume without recreating the collection and re-embedding memories.

## Troubleshooting

- **Restore fails with `SHA-256 mismatch`:** The backup archive was truncated or modified in transit. Re-transfer the backup and re-run `./scripts/restore.sh --verify-only <backup>`.
- **Kor composite index errors after restore:** `kor` runs `kor index apply` and `kor index backfill` automatically on startup (`KOR_APPLY_INDEXES=true`). To force a full index backfill, restart `kor` once with `KOR_BACKFILL_FORCE=true`.
- **Typesense collection missing after `--skip-typesense` backup:** `scheduler` recreates the `conversations` collection schema automatically on startup (`services/scheduler/typesense_bootstrap.py`).
- **Port already in use during `restore-drill.sh`:** The drill picks a free ephemeral port on `127.0.0.1` automatically; override with `OMI_BACKEND_PORT=<port>` if needed.
