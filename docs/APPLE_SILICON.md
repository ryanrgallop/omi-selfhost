# Apple Silicon (macOS Metal) Host-Bridge Guide

Docker containers on macOS run inside a Linux VM and cannot access the Apple Silicon GPU (Metal). `docker-compose.mlx.yml` bridges the containerized Omi stack to native macOS Metal inference servers over `host.docker.internal`.

## Architecture

| Workload | Where it runs | Endpoint bridged via `host.docker.internal` |
| --- | --- | --- |
| Core stack (`postgres`, `kor`, `redis`, `typesense`, `qdrant`, `pinecone-qdrant`, `omi-backend`, `omi-pusher`, `omi-finalizer`, `scheduler`) | Docker (ARM64) | Internal Compose network |
| LLM chat & embeddings | macOS host (Metal: Ollama, oMLX, LM Studio, `mlx_lm.server`) | `llm-shim` -> `http://host.docker.internal:11434/v1` (or `:8800/v1` for oMLX) |
| Speech-to-text (STT) | macOS host (Metal: `voxtral-asr`, `mlx_asr` / `parakeet-mlx`, `mlx-audio`) | `speech` (`STT_MODE=external`) -> `http://host.docker.internal:19081` |
| Speaker diarization (WeSpeaker) & Language ID (Whisper-base) | Docker (`speech`, ARM64 CPU) or optional host URLs | Runs locally in `speech` by default; optional `MLX_EMBEDDING_URL` / `MLX_LID_URL` |
| Text-to-speech (Kokoro) | Docker (`tts-kokoro`, ARM64 CPU ONNX) or optional host MLX | `TTS_MODE=local` by default; set `MLX_TTS_MODE=external` for `http://host.docker.internal:8081/v1/audio/speech` |

Because `speech` runs in `STT_MODE=external`, it does not download or load CPU `faster-whisper` weights, while still providing Omi's live-first priority queue, `/v2/transcribe`, `WS /v3/stream`, `/batch/metrics`, custom vocabulary keyterms forwarding, WeSpeaker speaker embeddings/diarization, and Whisper-base language gating.

## Recommended Host Port Plan

`omi-backend` publishes `127.0.0.1:8000` by default. Several MLX servers (including oMLX and `mlx_audio.server`) also default to port `8000`. Use non-overlapping host ports:

| Service | Host Port | Notes |
| --- | --- | --- |
| `omi-backend` (Docker published) | `8000` | Override with `OMI_BACKEND_PORT` in `.env` if needed |
| Ollama (chat + embeddings) | `11434` | Default Ollama port |
| oMLX (chat + optional embeddings) | `8800` | Pass `--port 8800` to avoid colliding with `omi-backend:8000` |
| MLX STT (`voxtral-asr` / `mlx_asr` / `mlx-audio`) | `19081` | Default `MLX_STT_URL` target |
| Optional MLX TTS (Kokoro) | `8081` | Default `MLX_TTS_URL` target when `MLX_TTS_MODE=external` |

## Quickstart

### 1. Start a Native Metal LLM & Embeddings Server

Choose either Ollama or oMLX (or combine oMLX for chat with Ollama for embeddings):

#### Option A: Ollama (chat + embeddings)

```bash
ollama pull qwen3:32b
ollama pull nomic-embed-text
```

Ollama listens on `127.0.0.1:11434` by default, which works directly with Docker Desktop and OrbStack. If your Docker runtime requires a non-loopback bind, start Ollama with `OLLAMA_HOST=0.0.0.0:11434`.

#### Option B: oMLX (chat + optional embeddings)

Run oMLX on port `8800` (avoiding `omi-backend` on `8000`) and point `.env` at it:

```env
MLX_LLM_BASE_URL=http://host.docker.internal:8800/v1
MLX_LLM_MODEL=mlx-community/Qwen3-30B-A3B-4bit
MLX_LLM_API_KEY=local

# Use oMLX embeddings or keep Ollama for nomic-embed-text (768 dims):
MLX_EMBED_BASE_URL=http://host.docker.internal:11434/v1
MLX_EMBED_MODEL=nomic-embed-text
EMBED_DIMS=768
```

Do not change `EMBED_DIMS` on an existing Qdrant volume without recreating the collection and re-embedding memories.

### 2. Start a Native Metal MLX STT Server

The `speech` container forwards audio as multipart `POST /v1/audio/transcriptions` (`file`, `response_format=verbose_json`, `model`, optional `language`, optional JSON array `keyterms`) and expects OpenAI `verbose_json` output (`text`, `language`, `segments[].{text,start,end,words}`).

#### Option A: `voxtral-asr`

Start your `voxtral-asr` server on host port `19081` (or your preferred port) bound so the Docker VM can reach it, then set in `.env`:

```env
MLX_STT_URL=http://host.docker.internal:19081
MLX_STT_MODEL=mistralai/Voxtral-Mini-3B-2507
# Set if your server requires bearer auth:
# MLX_STT_API_KEY=your-token
```

#### Option B: `mlx_asr` (`parakeet-mlx` or `mlx-qwen3-asr`)

`parakeet-mlx` runs NVIDIA Parakeet TDT v3 (`mlx-community/parakeet-tdt-0.6b-v3`, the same model family Omi's hosted window lane uses) natively on Metal with word timestamps and custom vocabulary boosting (`keyterms`).

Serve an OpenAI-compatible `/v1/audio/transcriptions` FastAPI endpoint (such as `mlx_asr`) on port `19081`:

```bash
uvicorn mlx_asr:app --host 0.0.0.0 --port 19081
```

`docker-compose.mlx.yml` already defaults `MLX_STT_URL` to `http://host.docker.internal:19081` and `MLX_STT_MODEL` to `mlx-community/parakeet-tdt-0.6b-v3`.

#### Option C: `mlx-audio`

```bash
pip install mlx-audio uvicorn fastapi
mlx_audio.server --host 0.0.0.0 --port 19081
```

Then set `MLX_STT_MODEL` in `.env` to the MLX ASR model ID served by `mlx-audio` (for example `mlx-community/whisper-large-v3-turbo` or `mlx-community/parakeet-tdt-0.6b-v3`).

### 3. Optional: Offload Kokoro TTS to Host Metal

Bundled `tts-kokoro` (`kokoro-onnx` INT8 on ARM64 CPU) runs quickly inside Docker and requires no host TTS process. To instead forward synthesis to an OpenAI-compatible host `/v1/audio/speech` server (such as `mlx-audio` serving Kokoro on port `8081`), add to `.env`:

```env
MLX_TTS_MODE=external
MLX_TTS_URL=http://host.docker.internal:8081/v1/audio/speech
MLX_TTS_MODEL=mlx-community/Kokoro-82M-bf16
```

### 4. Validate and Launch the Stack

```bash
./scripts/init-env.sh --provider mlx
# Edit .env if customizing MLX_* / LLM_* ports or models

docker compose -f docker-compose.yml -f docker-compose.mlx.yml config > /dev/null
docker compose -f docker-compose.yml -f docker-compose.mlx.yml up -d --wait
```

You can also export `COMPOSE_FILE=docker-compose.yml:docker-compose.mlx.yml` in your shell or `.env` so plain `docker compose up -d` always applies the MLX overlay.

## Overlay Environment Variables

All `MLX_*` variables are optional; unset variables fall back to the base `.env` variables or sensible host-bridge defaults.

| Variable | Default in `docker-compose.mlx.yml` | Purpose |
| --- | --- | --- |
| `HOST_GATEWAY_IP` | `host-gateway` | Override IP mapped to `host.docker.internal` |
| `MLX_LLM_BASE_URL` | `${LLM_BASE_URL:-http://host.docker.internal:11434/v1}` | Host LLM chat base URL |
| `MLX_LLM_API_KEY` | `${LLM_API_KEY:-local}` | Bearer key for host LLM |
| `MLX_LLM_MODEL` | `${LLM_MODEL:-qwen3:32b}` | Chat model name |
| `MLX_EMBED_BASE_URL` | `${EMBED_BASE_URL:-...}` | Host embeddings base URL |
| `MLX_EMBED_API_KEY` | `${EMBED_API_KEY:-...}` | Bearer key for host embeddings |
| `MLX_EMBED_MODEL` | `${EMBED_MODEL:-nomic-embed-text}` | Embeddings model name |
| `MLX_STT_MODE` | `external` | Overrides `.env` `STT_MODE=local` so STT uses the host bridge |
| `MLX_STT_URL` | `${STT_EXTERNAL_URL:-http://host.docker.internal:19081}` | Host MLX STT base or `/v1/audio/transcriptions` URL |
| `MLX_STT_API_KEY` | `${STT_EXTERNAL_API_KEY:-}` | Optional bearer key for host STT |
| `MLX_STT_MODEL` | `mlx-community/parakeet-tdt-0.6b-v3` | Model name sent to host STT |
| `MLX_SPEECH_MAX_CONCURRENCY` | `2` | Concurrent external STT requests allowed by `speech` |
| `MLX_LID_URL` | `""` (in-container) | Optional host `/v2/language` server URL |
| `MLX_EMBEDDING_URL` | `""` (in-container) | Optional host `/v2/embedding` server URL |
| `MLX_TTS_MODE` | `${TTS_MODE:-local}` | `local` (bundled ONNX) or `external` (host `/v1/audio/speech`) |
| `MLX_TTS_URL` | `${TTS_EXTERNAL_URL:-http://host.docker.internal:8081/v1/audio/speech}` | Host TTS endpoint when `external` |
| `MLX_TTS_API_KEY` | `${TTS_EXTERNAL_API_KEY:-}` | Optional bearer key for host TTS |
| `MLX_TTS_MODEL` | `${TTS_EXTERNAL_MODEL:-kokoro}` | Model name sent to host TTS |

## Host-Bridge Smoke Check

After booting the stack with `-f docker-compose.mlx.yml`, confirm the containers resolve `host.docker.internal` and complete requests through the bridge:

```bash
# 1. Confirm speech is running in external STT mode and healthy
docker compose -f docker-compose.yml -f docker-compose.mlx.yml exec -T speech \
  curl -fsS http://127.0.0.1:8080/health

# 2. Confirm llm-shim reaches the host LLM over host.docker.internal
docker compose -f docker-compose.yml -f docker-compose.mlx.yml exec -T llm-shim \
  python3 -c "import json, urllib.request; \
  req = urllib.request.Request('http://127.0.0.1:8085/v1/chat/completions', \
    data=json.dumps({'model':'auto','messages':[{'role':'user','content':'Reply with ok'}]}).encode(), \
    headers={'Content-Type':'application/json'}); \
  print(urllib.request.urlopen(req, timeout=30).read().decode()[:200])"

# 3. Confirm llm-shim reaches host embeddings
docker compose -f docker-compose.yml -f docker-compose.mlx.yml exec -T llm-shim \
  python3 -c "import json, urllib.request; \
  req = urllib.request.Request('http://127.0.0.1:8085/v1/embeddings', \
    data=json.dumps({'model':'auto','input':'host bridge check'}).encode(), \
    headers={'Content-Type':'application/json'}); \
  data = json.loads(urllib.request.urlopen(req, timeout=30).read().decode()); \
  print('embedding_dims=', len(data['data'][0]['embedding']))"

# 4. Run the full 6-test end-to-end verification suite against the running stack
COMPOSE_PROJECT_NAME=omi-selfhost python3 scripts/verify-stack.py --use-running
```

## macOS Docker Runtime Notes

- **Docker Desktop for Mac:** `host.docker.internal` reaches host services listening on `127.0.0.1` or `0.0.0.0` out of the box.
- **OrbStack:** `host.docker.internal` reaches host services listening on `127.0.0.1` or `0.0.0.0` out of the box with low memory overhead.
- **Colima:** `host.docker.internal:host-gateway` resolves to Lima's host gateway (`192.168.5.2` / `host.lima.internal`).
  - With default Colima user-mode networking, `192.168.5.2` forwards to macOS host services.
  - With `--network-address` (routed VM networking), bind host services to `0.0.0.0` and allow incoming connections from the VM in macOS Firewall if enabled.
  - If your Colima VM uses custom `DOCKER-USER` iptables rules blocking container forwarding to RFC1918 / `192.168.5.2`, bridge containers will receive `Connection refused` on `host.docker.internal` until forwarding to the host gateway is permitted.

## Unified Memory Sizing

Because LLM and STT inference run natively on macOS Metal outside Docker, keep the Linux VM memory limit modest so macOS retains unified memory for Metal weights and KV cache:

- **24-32 GB Mac:** Allocate `4-6 GB` RAM to Docker; run an 8B-14B quantized chat model + `parakeet-tdt-0.6b-v3` on Metal.
- **64 GB+ Mac:** Allocate `6-8 GB` RAM to Docker; run a 32B+ quantized chat model + `parakeet-tdt-0.6b-v3` or `Voxtral` + optional Kokoro MLX on Metal.

## Troubleshooting

- **`Connection refused` to `host.docker.internal:<port>`:** Verify the host server is running (`curl http://127.0.0.1:<port>/health`), check whether your Docker runtime requires binding the host server to `0.0.0.0`, and check macOS Firewall or custom Colima `DOCKER-USER` rules.
- **Port `8000` already in use:** Move oMLX / `mlx_audio.server` to `--port 8800` (or set `OMI_BACKEND_PORT=8010` in `.env` and update `OMI_LOCAL_STORAGE_PHONE_HOSTS`).
- **`speech` container returns `503` on `/health`:** On first start, `speech` downloads WeSpeaker and `openai/whisper-base` (~300 MB) into `speech_hf_cache`. Check progress with `docker compose logs -f speech`.
- **Host STT returns `404` or `422`:** Confirm `MLX_STT_URL` points to the server root (e.g. `http://host.docker.internal:19081`) or full `/v1/audio/transcriptions` URL and that `MLX_STT_MODEL` matches a model accepted by your host STT server.
