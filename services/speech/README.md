# speech

Unified self-hosted speech service for `omi-selfhost` providing:

- **STT** (`/v1/transcribe`, `/v2/transcribe`, `/v1/audio/transcriptions`, `WS /v3/stream`, `/batch/metrics`):
  - `STT_MODE=local`: local `faster-whisper` (CTranslate2, multi-arch `arm64`/`amd64`, CPU `int8` or CUDA `float16`).
  - `STT_MODE=external`: forwards transcription requests to a host or remote OpenAI-compatible / MLX (`mlx_asr` / `voxtral-asr`) endpoint (`STT_EXTERNAL_URL`), while preserving live-first queueing, `/batch/metrics`, keyterms forwarding, and diarization.
- **Speaker Embedding & Diarization** (`/v2/embedding`, integrated into `/v2/transcribe` & `/v3/stream`):
  - Local `pyannote/wespeaker-voxceleb-resnet34-LM` speaker embeddings + average-linkage AHC cosine clustering (`SPEAKER_0`, `SPEAKER_1`, ...).
- **Spoken Language Gate** (`/v2/language`):
  - Local `openai/whisper-base` single-step language-token probability gate (`route: "parakeet" | "multilingual"`).

## Roles

Set `SPEECH_ROLE` to run everything in one container (`all`, default) or isolate subsystems into separate containers (`stt`, `embedding`, `lid`) using `SPEAKER_EMBEDDING_EXTERNAL_URL` and `LID_EXTERNAL_URL`.

## Environment Variables

| Variable | Default | Purpose |
|---|---|---|
| `SPEECH_HOST` | `0.0.0.0` | Bind address |
| `SPEECH_PORT` | `8080` | Listen port (`omi-backend` expects `8080` for window replicas) |
| `SPEECH_ROLE` | `all` | `all`, `stt`, `embedding`, or `lid` |
| `STT_MODE` | `local` | `local` (`faster-whisper`) or `external` (`STT_EXTERNAL_URL`) |
| `STT_MODEL` | `whisper-small` | Local `faster-whisper` model name/path (`whisper-base`, `whisper-small`, `whisper-large-v3-turbo`) or external model ID |
| `STT_DEVICE` | `auto` | `auto`, `cpu`, or `cuda` |
| `STT_COMPUTE_TYPE` | `auto` | `auto`, `int8`, `float16`, `float32` |
| `STT_CPU_THREADS` | `0` (auto: `min(4, cpu_count)`) | Explicit CTranslate2 CPU threads (`0` auto-selects up to 4 threads on CPU) |
| `STT_VAD_FILTER` | `false` | Enable CTranslate2 Silero VAD pre-filter in local mode |
| `STT_EXTERNAL_URL` | `""` | External STT base URL or `/v1/audio/transcriptions` URL |
| `STT_EXTERNAL_API_KEY` | `""` | Optional bearer token for `STT_EXTERNAL_URL` |
| `STT_EXTERNAL_TIMEOUT_SECONDS` | `120` | Upstream HTTP read timeout in seconds |
| `SPEECH_MAX_CONCURRENCY` | `1` (`2` external) | Max concurrent STT decodes |
| `SPEECH_LIVE_FIRST` | `true` | Prioritize `X-Omi-STT-Surface: live-window` over backfill |
| `LID_ENABLED` | `true` | Enable `/v2/language` |
| `LID_MODEL` | `whisper-base` | Language ID model (`openai/whisper-base`) |
| `LID_EXTERNAL_URL` | `""` | Optional external LID service URL |
| `EMBEDDING_ENABLED` | `true` | Enable `/v2/embedding` |
| `EMBEDDING_MODEL_ID` | `pyannote/wespeaker-voxceleb-resnet34-LM` | HuggingFace speaker embedding model |
| `SPEAKER_EMBEDDING_EXTERNAL_URL` | `""` | Optional external embedding service URL |
| `SPEAKER_AHC_THRESHOLD` | `0.55` | Cosine distance clustering threshold |

## CUDA Build (Linux NVIDIA GPU)

Pass `--build-arg TORCH_FLAVOR=cu126` (or `cu128` for Blackwell GPUs) when building the image, or use the root `docker-compose.gpu.yml` overlay (`docs/GPU.md`).

## Verification

```bash
COMPOSE_PROJECT_NAME=omi-ci-speech bash services/speech/tests/run.sh
```
