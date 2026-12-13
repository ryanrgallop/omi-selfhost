# llm-shim

OpenAI-compatible proxy for Bring-Your-Own LLM chat completions, BYO embeddings, and a local OpenAI Files API with document text extraction.

## Endpoints

- `GET /health`, `GET /v1/health` — liveness check (`{"ok": true, ...}`).
- `GET /v1/models` — lists configured `LLM_MODEL` and `EMBED_MODEL`.
- `POST /v1/chat/completions` — normalizes chat requests (model rewrite, system-only turn promotion, optional `max_tokens` drop, non-stream `stream_options` drop), inlines `type: "file"` document attachments, and forwards (streaming or non-streaming) to `LLM_BASE_URL/chat/completions`.
- `POST /v1/embeddings` — rewrites model to `EMBED_MODEL`, decodes `cl100k_base` token-id inputs to text when needed, and forwards to `EMBED_BASE_URL/embeddings`.
- `POST /v1/files`, `GET /v1/files`, `GET /v1/files/<id>`, `GET /v1/files/<id>/content`, `DELETE /v1/files/<id>` — local Files API extracting PDF (text + scanned page JPEG rendering), DOCX, XLSX, PPTX, HTML, ODT, RTF, TXT, and MD locally.

## Environment Variables

| Variable | Default | Purpose |
|---|---|---|
| `SHIM_HOST` | `0.0.0.0` | Bind address |
| `SHIM_PORT` | `8085` | Listen port |
| `LLM_BASE_URL` | `http://host.docker.internal:11434/v1` | Upstream OpenAI-compatible chat base URL |
| `LLM_API_KEY` | `""` | Bearer token for upstream chat |
| `LLM_MODEL` | `""` | Model name sent to upstream chat (empty keeps caller model) |
| `LLM_TIMEOUT_SECONDS` | `300` | Upstream HTTP timeout in seconds |
| `LLM_DROP_MAX_TOKENS` | `1` | Drop `max_tokens`/`max_completion_tokens` (`0` to keep) |
| `EMBED_BASE_URL` | `LLM_BASE_URL` | Upstream OpenAI-compatible embeddings base URL |
| `EMBED_API_KEY` | `LLM_API_KEY` | Bearer token for upstream embeddings |
| `EMBED_MODEL` | `""` | Model name sent to upstream embeddings (empty keeps caller model) |
| `EMBED_DIMS` | `""` | Optional target dimensions (sent only if `EMBED_FORWARD_DIMENSIONS=1`) |
| `EMBED_FORWARD_DIMENSIONS` | `0` | Forward `dimensions=EMBED_DIMS` when omitted by caller |
| `EMBED_DECODE_TOKENS` | `1` | Decode `cl100k_base` token-id arrays to text before forwarding |
| `SHIM_FILES_DIR` | `/data/files` | Directory for uploaded files and extracted text |
| `SHIM_FILES_MAX_TEXT_CHARS` | `200000` | Per-attachment text cap (`0` disables truncation) |
| `SHIM_FILES_MAX_PAGE_IMAGES` | `20` | Max scanned PDF pages rendered to JPEG (`0` disables limit) |
| `SHIM_LOG_PATH` | `""` | Optional path to append metadata-only JSONL request logs |

## Verification

```bash
COMPOSE_PROJECT_NAME=omi-ci-oss-5 bash services/llm-shim/tests/run.sh
```
