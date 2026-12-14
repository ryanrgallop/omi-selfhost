# omi-selfhost

Self-hosted Docker Compose stack and containerized Android APK builder for running Omi with your own LLM, embedding, and voice services.

## Architecture

```mermaid
flowchart LR
  Mobile["Android APK (mobile/)"] -->|"HTTP / WebSocket :8000"| Backend["omi-backend (:8080)"]
  Backend -->|"WS proxy"| Pusher["omi-pusher (:8080)"]
  Backend -->|"HTTP / loopback queue"| Finalizer["omi-finalizer (:8080)"]
  Scheduler["scheduler (:8099)"] -->|"Outbox & cron loops"| Backend

  Backend & Pusher & Finalizer & Scheduler --> Kor["kor (:6565, Firestore wire)"]
  Kor --> Postgres["postgres:16 (:5432)"]
  Backend & Pusher & Finalizer & Scheduler --> Redis["redis:7 (:6379)"]
  Backend & Scheduler --> Typesense["typesense:27.1 (:8108)"]
  Backend & Scheduler --> PineconeQdrant["pinecone-qdrant (:8090)"]
  PineconeQdrant --> Qdrant["qdrant:v1.13.4 (:6333)"]

  Backend & Finalizer & Scheduler --> LLMShim["llm-shim (:8085)"]
  LLMShim -->|"OpenAI /v1 chat & embeddings"| BYOLLM["BYO LLM (Ollama / vLLM / OpenRouter / MLX)"]

  Backend & Pusher & Finalizer --> Speech["speech (:8080, STT + WeSpeaker + LID)"]
  Speech -.->|"STT_MODE=external"| HostSTT["External / MLX STT"]

  Backend --> TTS["tts-kokoro (:8095)"]
  TTS -.->|"TTS_MODE=external"| HostTTS["External / MLX TTS"]
```

For service-by-service contracts, data flows, storage layout, and patch details, see [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

### Compose Services

| Service | Internal Port | Host Port | Role |
| --- | --- | --- | --- |
| `omi-backend` | `8080` | `127.0.0.1:8000` | Main FastAPI API, native auth (`/v1/auth/*`), local blob storage (`/_local/storage`) |
| `omi-pusher` | `8080` | - | Live audio streaming and transcript ingestion worker |
| `omi-finalizer` | `8080` | - | Conversation finalization worker (loopback Cloud Tasks shim) |
| `scheduler` | `8099` | - | Typesense bootstrap, memory maintenance, enrichment pull, v3 reconcile, daily summaries |
| `kor` | `6565` | - | Firestore gRPC wire server backed by PostgreSQL with idempotent index bootstrap |
| `postgres` | `5432` | - | PostgreSQL 16 storage for Kor documents and native auth |
| `redis` | `6379` | - | Session state, sync jobs, and locks |
| `typesense` | `8108` | - | Full-text conversation search |
| `pinecone-qdrant` | `8090` | - | Pinecone REST adapter backed by Qdrant |
| `qdrant` | `6333` | - | Vector storage for memory embeddings |
| `llm-shim` | `8085` | - | OpenAI chat and embeddings adapter plus local `/v1/files` document extraction |
| `speech` | `8080` | - | Local or external STT, WeSpeaker speaker embeddings/diarization, Whisper LID |
| `tts-kokoro` | `8095` | - | Gemini-shaped SSE TTS backed by local `kokoro-onnx` or external `/v1/audio/speech` |

## Prerequisites

- Docker Engine 24+ and Docker Compose v2 (`docker compose`)
- At least 16 GB RAM recommended when running bundled local STT (`whisper-large-v3-turbo`), embeddings, and LLM inference; 8 GB+ for Docker alone when using remote APIs or Apple Silicon host-bridge servers
- Python 3 (stdlib only) to run `scripts/verify-stack.py`
- On Colima/Lima with bridged host builds, Compose already sets `network: host` on build steps; pass `--network=host` if invoking manual `docker build` commands

## Quickstart

1. **Clone the repository and create `.env`:**

```bash
git clone https://github.com/ryanrgallop/omi-selfhost.git
cd omi-selfhost
cp .env.example .env
```

2. **Generate secrets and configure providers in `.env`:**

Set strong random values for `OMI_ENCRYPTION_SECRET` (minimum 48 characters), `OMI_AUTH_JWT_SECRET`, `POSTGRES_PASSWORD`, and `TYPESENSE_API_KEY`:

```bash
python3 -c 'import secrets; print("OMI_ENCRYPTION_SECRET=" + secrets.token_hex(32)); print("OMI_AUTH_JWT_SECRET=" + secrets.token_hex(32))'
```

Edit `.env` with one of the [BYO Provider Examples](#byo-provider-env-examples) below.

3. **Validate Compose configuration and start the stack:**

```bash
docker compose config > /dev/null
docker compose up -d --build --wait
```

On first boot, `speech` downloads WeSpeaker and `openai/whisper-base` (plus the configured `faster-whisper` model when `STT_MODE=local`), and `tts-kokoro` downloads `kokoro-v1.0.int8.onnx` and `voices-v1.0.bin`. Watch download and startup readiness with:

```bash
docker compose logs -f speech tts-kokoro omi-backend
```

4. **Verify health and run the automated checks:**

```bash
# Public-repo hygiene check
bash ./scripts/hygiene.sh

# Backend health check
curl -fsS http://127.0.0.1:8000/v1/health

# Isolated 6-proof E2E verification with the built-in mock LLM
python3 scripts/verify-stack.py --llm-mode mock --build

# Or run the 6-proof E2E suite against your already-running configured stack
COMPOSE_PROJECT_NAME=omi-selfhost python3 scripts/verify-stack.py --use-running
```

`scripts/verify-stack.py` verifies live `/v4/listen` finalization, offline `/v2/sync-local-files` with Opus frames, speaker enrollment and 2-speaker diarization, Typesense + Qdrant search, Ask Omi chat with PDF attachment + Kokoro TTS, and daily summary + full account storage purge.

5. **Build the Android APK (optional):**

```bash
./scripts/build-android.sh --api-url https://omi.example.com
```

See [mobile/README.md](mobile/README.md) for custom release keystores, ABI flags, and the GitHub Actions workflow template (`.github/workflows/build-android.yml`).

## BYO Provider `.env` Examples

`llm-shim` exposes a single OpenAI-compatible surface to Omi while allowing separate chat (`LLM_*`) and embedding (`EMBED_*`) upstreams. Do not change `EMBED_DIMS` on an existing Qdrant volume without recreating `qdrant_data` or switching `PINECONE_INDEX_NAME`.

### Ollama (Local or LAN)

```env
LLM_BASE_URL=http://host.docker.internal:11434/v1
LLM_API_KEY=local
LLM_MODEL=qwen3:32b
LLM_TIMEOUT_SECONDS=300

EMBED_BASE_URL=http://host.docker.internal:11434/v1
EMBED_API_KEY=local
EMBED_MODEL=nomic-embed-text
EMBED_DIMS=768
```

If Ollama runs on the same Linux/macOS host, ensure it listens on an interface reachable from containers (`OLLAMA_HOST=0.0.0.0:11434` when required by your Docker runtime).

### vLLM

Run vLLM on a port other than `8000` (for example `8001` for chat and `8002` for embeddings, or change `OMI_BACKEND_PORT` in `.env`) if co-located on the same host as `omi-backend`:

```env
LLM_BASE_URL=http://host.docker.internal:8001/v1
LLM_API_KEY=local
LLM_MODEL=Qwen/Qwen3-32B-AWQ
LLM_TIMEOUT_SECONDS=300

EMBED_BASE_URL=http://host.docker.internal:8002/v1
EMBED_API_KEY=local
EMBED_MODEL=BAAI/bge-base-en-v1.5
EMBED_DIMS=768
```

### OpenRouter

Pair OpenRouter chat completions with local Ollama embeddings (or an external OpenAI-compatible embeddings provider such as `https://api.openai.com/v1` with `text-embedding-3-small` and `EMBED_DIMS=1536`):

```env
LLM_BASE_URL=https://openrouter.ai/api/v1
LLM_API_KEY=sk-or-v1-your-key
LLM_MODEL=qwen/qwen3-32b
LLM_TIMEOUT_SECONDS=120

EMBED_BASE_URL=http://host.docker.internal:11434/v1
EMBED_API_KEY=local
EMBED_MODEL=nomic-embed-text
EMBED_DIMS=768
```

### Apple Silicon MLX (macOS Metal Host-Bridge)

Use `docker-compose.mlx.yml` to run LLM (`oMLX` on `:8800` or Ollama on `:11434`), STT (`voxtral-asr`, `mlx_asr` / `parakeet-mlx`, or `mlx-audio` on `:19081`), and optional TTS (`mlx-audio` Kokoro on `:8081`) natively on macOS Metal while keeping the rest of the stack in Docker:

```env
MLX_LLM_BASE_URL=http://host.docker.internal:8800/v1
MLX_LLM_API_KEY=local
MLX_LLM_MODEL=mlx-community/Qwen3-30B-A3B-4bit

MLX_EMBED_BASE_URL=http://host.docker.internal:11434/v1
MLX_EMBED_API_KEY=local
MLX_EMBED_MODEL=nomic-embed-text
EMBED_DIMS=768

MLX_STT_MODE=external
MLX_STT_URL=http://host.docker.internal:19081
MLX_STT_MODEL=mlx-community/parakeet-tdt-0.6b-v3
```

Start with the overlay:

```bash
docker compose -f docker-compose.yml -f docker-compose.mlx.yml up -d --wait
```

See [docs/APPLE_SILICON.md](docs/APPLE_SILICON.md) for host server commands, port plan, unified memory sizing, and smoke checks.

## Native Auth & Remote Access

- **Native auth (`OMI_AUTH_MODE=native`):** Accounts and refresh tokens are stored in Kor/Postgres and signed with `OMI_AUTH_JWT_SECRET`. Set `OMI_AUTH_ALLOW_SIGNUP=false` after creating your user(s) to close open registration, or set `OMI_AUTH_SINGLE_USER=true` for a single-owner deployment.
- **Reverse proxy & mobile URLs:** `omi-backend` binds `127.0.0.1:8000` by default. Put a TLS reverse proxy (Caddy, Nginx, or a private tailnet proxy) in front of it, set `OMI_PUBLIC_URL=https://omi.example.com`, and include your proxy host(s) in `OMI_LOCAL_STORAGE_PHONE_HOSTS` so phone clients can fetch stored audio clips.

## Backup, Restore & Upgrade

- **Backup:** `./scripts/backup.sh --archive` creates a checksummed archive of Postgres (`pg_dump -Fc`), Qdrant snapshots, Typesense snapshots, Redis RDB, `omi_state`, and `llm_shim_files`.
- **Restore:** `./scripts/restore.sh --verify-only <archive>` verifies integrity; `./scripts/restore.sh <archive>` restores onto a clean or existing stack.
- **Restore drill:** `./scripts/restore-drill.sh` boots an isolated stack, seeds audio/memories/files, backs up, wipes volumes, restores, and compares outputs byte-for-byte.
- **Upgrade:** `./scripts/upgrade.sh --pull` takes a pre-upgrade backup, pulls updated base images, rebuilds local services, and brings the stack up cleanly.

See [docs/OPERATIONS.md](docs/OPERATIONS.md) for the full operations runbook.

## Pinned Upstream Revision Policy

`omi-selfhost` builds against exact upstream commit SHAs rather than floating branches so every patch series (`git apply --check`) and build remains reproducible:

| Upstream | Repository | Pinned Commit | Pin File | Patch Series |
| --- | --- | --- | --- | --- |
| Omi backend & mobile | `https://github.com/BasedHardware/omi.git` | `ffa1426a0f64551837f35cf261c4758c14b10b31` | [patches/upstream.env](patches/upstream.env) | `patches/backend/`, `patches/auth/`, `mobile/patches/` |
| Kor (Firestore on Postgres) | `https://github.com/omelas-tech/kor.git` | `376abea79931c0d68893b9b699674ac092344b80` | [services/kor/upstream.env](services/kor/upstream.env) | `services/kor/patches/` |

When bumping a pinned upstream SHA:

1. Update `OMI_UPSTREAM_SHA` in [patches/upstream.env](patches/upstream.env) (and `OMI_INDEXES_SOURCE_SHA` / `KOR_UPSTREAM_SHA` in [services/kor/upstream.env](services/kor/upstream.env) if changed).
2. Verify all patches apply cleanly against the new SHA with `git apply --check` and rebase any conflicting hunks.
3. Rebuild images (`docker compose build`), run `bash ./scripts/hygiene.sh`, `python3 scripts/verify-stack.py --llm-mode mock --build`, `./scripts/restore-drill.sh`, and `./scripts/build-android.sh --api-url https://omi.example.com`.

## Troubleshooting

- **`speech` or `tts-kokoro` reports unhealthy (`503`) on first boot:** Both containers download model weights into persistent volumes (`speech_hf_cache` and `kokoro_cache`) on first start. Inspect download progress with `docker compose logs -f speech tts-kokoro`.
- **`llm-shim` fails with `Connection refused` to `host.docker.internal`:** Verify the host LLM server is running and bound to an address reachable by Docker (`0.0.0.0` for Colima/Linux bridges, or `127.0.0.1` for Docker Desktop/OrbStack), and check host firewall rules.
- **Qdrant vector dimension error after changing `EMBED_MODEL` or `EMBED_DIMS`:** Qdrant fixes collection vector dimensions at creation. Either switch `PINECONE_INDEX_NAME` to a new name or recreate the `qdrant_data` volume and re-embed.
- **Port `8000` already in use:** Set `OMI_BACKEND_PORT=8010` in `.env` and update `OMI_LOCAL_STORAGE_PHONE_HOSTS` accordingly, or move co-located vLLM / oMLX servers to another port (such as `8800`).
- **Docker build DNS failures on Colima:** Pass `--network=host` to manual `docker build` commands (`docker-compose.yml` and `scripts/build-android.sh` already set this).
- **Android APK build OOM on `<8 GiB` Docker VMs:** `mobile/entrypoint.sh` automatically detects `<8 GiB` RAM, switches to single-worker mode, and splits Kotlin/Java/NDK compilation from R8 so `KotlinCompileDaemon` does not stay resident during R8. On macOS, allocate at least `6 GiB` to your Docker VM or run `.github/workflows/build-android.yml` on `ubuntu-latest`.

## Status & Limitations

`omi-selfhost` is an early v0.1 release verified end-to-end via automated container tests (`scripts/verify-stack.py` with a mock LLM and `scripts/restore-drill.sh`). Before deploying for daily use, note these current limits:

- **Mobile client:** Android only (`mobile/`). iOS builds are not yet packaged.
- **Notifications:** Firebase Cloud Messaging (FCM) is disabled by design; push notifications are not sent.
- **Not included in v0.1:** Local maps/geocoding, Dream background agent sweeps, and the Omi desktop app.
- **Local STT defaults:** The bundled `speech` container runs on CPU by default (`STT_MODEL=whisper-large-v3-turbo`); for real-time performance, use `STT_MODE=external` (e.g. Apple Silicon MLX via `docker-compose.mlx.yml`) or configure a smaller Whisper model on CPU hosts.
- **Remote exposure:** Keep `omi-backend` bound to `127.0.0.1` behind a private network (such as WireGuard/Tailscale) until `/_local/storage` authentication and HTTPS reverse-proxy link rewriting are hardened in v0.2.

## License

[MIT](LICENSE)
