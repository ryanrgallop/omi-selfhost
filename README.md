# omi-selfhost

Self-hosted Docker stack and Android build toolkit for running core Omi features with your own LLM and voice stack.

> Status: Early v0.1 build in progress.

## Architecture

- **Database & Search:** PostgreSQL 16 + Kor (Firestore wire protocol on Postgres), Redis, Typesense, Qdrant + `pinecone-qdrant` REST adapter.
- **Bring-Your-Own LLM & Embeddings (`llm-shim`):** Any OpenAI-compatible chat and embeddings endpoint (Ollama, vLLM, LM Studio, oMLX, OpenRouter, or OpenAI) plus a local Files API for document Q&A.
- **Bring-Your-Own Voice (`speech` + `tts-kokoro`):** Bundled local STT (Faster-Whisper/Parakeet), WeSpeaker diarization, Whisper LID, and Kokoro TTS, or point at host/external speech services (including Apple Silicon MLX via `docker-compose.mlx.yml`).
- **Native Self-Hosted Auth:** Email/password + JWT authentication stored in Postgres/Kor without Firebase Auth emulators.
- **Android Builder:** Containerized Flutter build script producing a sideloadable APK targeting your own server URL.

## Configuration

Copy `.env.example` to `.env` and set your LLM, embedding, and voice endpoints before running `docker compose up -d`.

## License

MIT
