# tts-kokoro

Gemini-shaped streaming TTS adapter for `omi-selfhost` backed by Kokoro.

`omi-backend` (`backend/utils/tts.py`) posts GenerateContent requests to `OMI_GEMINI_TTS_URL` (`POST /v1beta/models/<model>:streamGenerateContent?alt=sse`), reads base64 24 kHz mono signed 16-bit PCM (`audio/L16;codec=pcm;rate=24000`) from SSE events, and incrementally transcodes it to MP3 with FFmpeg.

## Modes

- `TTS_MODE=local` (default): runs bundled `kokoro-onnx` on CPU (multi-arch `arm64`/`amd64`). On first start, downloads `kokoro-v1.0.int8.onnx` and `voices-v1.0.bin` into `KOKORO_CACHE_DIR` (`/data/kokoro-cache`).
- `TTS_MODE=external`: forwards synthesis to an external OpenAI-compatible `/v1/audio/speech` endpoint (`TTS_EXTERNAL_URL`), such as a host Apple Silicon MLX Kokoro server, without downloading or loading local ONNX weights.

## Endpoints

- `GET /health` — returns `200` when ready (`503` while loading local weights or on initialization failure).
- `GET /voices` — returns the 30 Gemini-to-Kokoro voice mappings and default voice (`Charon` -> `am_michael`).
- `POST /v1beta/models/<model>:streamGenerateContent` — Gemini SSE streaming TTS endpoint (supports `voiceConfig.voice` and `voiceConfig.prebuiltVoiceConfig.voiceName`).
- `POST /v1/audio/speech` — OpenAI-compatible speech endpoint (`response_format`: `pcm` or `wav`, 24 kHz mono 16-bit).

## Environment Variables

| Variable | Default | Purpose |
|---|---|---|
| `TTS_HOST` | `0.0.0.0` | Bind address |
| `TTS_PORT` | `8095` | Listen port (`OMI_TTS_PORT` fallback) |
| `TTS_MODE` | `local` | `local` (bundled `kokoro-onnx`) or `external` (`TTS_EXTERNAL_URL`) |
| `TTS_EXTERNAL_URL` | `""` | External OpenAI-compatible base or `/v1/audio/speech` URL (`KOKORO_URL` fallback) |
| `TTS_EXTERNAL_API_KEY` | `""` | Optional bearer token for `TTS_EXTERNAL_URL` |
| `TTS_EXTERNAL_MODEL` | `kokoro` | Model name sent to `TTS_EXTERNAL_URL` (`KOKORO_MODEL` fallback) |
| `TTS_EXTERNAL_TIMEOUT_SECONDS` | `120` | Upstream read timeout in seconds |
| `TTS_EXTERNAL_VOICE_MIX_SEP` | `,` | Separator for blended voices in external mode (`,`, `+`, or `first`) |
| `KOKORO_CACHE_DIR` | `/data/kokoro-cache` | Directory for cached ONNX model and voices files |
| `KOKORO_MODEL_FILE` | `kokoro-v1.0.int8.onnx` | Model filename (`kokoro-v1.0.onnx` for FP32, `kokoro-v1.0.int8.onnx` for INT8) |
| `KOKORO_VOICES_FILE` | `voices-v1.0.bin` | Voices bundle filename |
| `KOKORO_MODEL_PATH` | `<cache>/<model>` | Explicit path to pre-mounted ONNX model file |
| `KOKORO_VOICES_PATH` | `<cache>/<voices>` | Explicit path to pre-mounted voices file |
| `KOKORO_MODEL_URL` | GitHub release URL | Override download URL for ONNX model |
| `KOKORO_VOICES_URL` | GitHub release URL | Override download URL for voices bundle |
| `TTS_SPEED` | `1.0` | Default speaking rate (`0.5` to `2.0`) |
| `TTS_MAX_CHARS` | `20000` | Maximum characters accepted per request |
| `TTS_MAX_CONCURRENCY` | `2` | Maximum concurrent local ONNX syntheses |

## Verification

```bash
COMPOSE_PROJECT_NAME=omi-ci-oss-6 bash services/tts-kokoro/tests/run.sh
```
