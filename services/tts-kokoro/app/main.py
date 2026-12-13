from __future__ import annotations

import asyncio
import base64
import json
import logging
import time
from collections.abc import AsyncIterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import aclosing, asynccontextmanager, suppress
from typing import Any, Optional

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from .config import TtsConfig
from .engine import (
    PCM_MIME,
    SAMPLE_RATE,
    ExternalSpeechEngine,
    LocalKokoroEngine,
    TtsEmptyAudioError,
    TtsEngineError,
    TtsNotReadyError,
    TtsUnavailableError,
    TtsUpstreamError,
    pcm_to_wav,
)
from .voices import DEFAULT_GEMINI_VOICE, VOICES, parse_gemini_request, resolve_voice

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger("omi-tts")


def sse_audio_event(pcm: bytes) -> bytes:
    payload = {
        "candidates": [
            {
                "content": {
                    "role": "model",
                    "parts": [
                        {
                            "inlineData": {
                                "mimeType": PCM_MIME,
                                "data": base64.b64encode(pcm).decode("ascii"),
                            }
                        }
                    ],
                }
            }
        ]
    }
    return b"data: " + json.dumps(payload, separators=(",", ":")).encode("utf-8") + b"\n\n"


def _error_response(status_code: int, message: str) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={"error": {"code": status_code, "message": message}},
    )


def create_app(config: Optional[TtsConfig] = None) -> FastAPI:
    cfg = config or TtsConfig.from_env()
    local_engine = LocalKokoroEngine(cfg) if cfg.mode == "local" else None
    external_engine = ExternalSpeechEngine(cfg) if cfg.mode == "external" else None
    engine: LocalKokoroEngine | ExternalSpeechEngine = (
        local_engine if local_engine is not None else external_engine  # type: ignore[assignment]
    )

    loader_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="kokoro-load")
    load_error: Optional[str] = None
    loader_task: Optional[asyncio.Task[None]] = None

    async def _load_local() -> None:
        nonlocal load_error
        assert local_engine is not None
        loop = asyncio.get_running_loop()
        try:
            await loop.run_in_executor(loader_pool, local_engine.load)
        except Exception as exc:
            load_error = f"{type(exc).__name__}: {exc}"
            logger.exception("Failed to load local Kokoro engine: %s", exc)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        nonlocal loader_task
        if local_engine is not None:
            loader_task = asyncio.create_task(_load_local())
        else:
            logger.info(
                "TTS adapter ready in external mode -> %s (model=%s)",
                cfg.external_url,
                cfg.external_model,
            )
        try:
            yield
        finally:
            if loader_task is not None and not loader_task.done():
                loader_task.cancel()
                with suppress(asyncio.CancelledError):
                    await loader_task
            await engine.close()
            loader_pool.shutdown(wait=False)

    app = FastAPI(title="omi-selfhost gemini-kokoro TTS adapter", lifespan=lifespan)

    @app.get("/health")
    async def health() -> JSONResponse:
        ready = (load_error is None) and engine.ready
        status = "ok" if ready else ("error" if load_error is not None else "loading")
        body: dict[str, Any] = {
            "status": status,
            "ready": ready,
            "mode": cfg.mode,
            "voices": len(VOICES),
            "sample_rate": SAMPLE_RATE,
        }
        if local_engine is not None:
            body["model"] = cfg.model_path.name
            body["loaded_voices"] = local_engine.loaded_voices
        else:
            body["upstream_url"] = cfg.external_url
            body["model"] = cfg.external_model
        if load_error is not None:
            body["error"] = load_error
        return JSONResponse(status_code=200 if ready else 503, content=body)

    @app.get("/voices")
    async def voices() -> JSONResponse:
        return JSONResponse(
            status_code=200,
            content={
                "default": DEFAULT_GEMINI_VOICE,
                "count": len(VOICES),
                "voices": VOICES,
            },
        )

    @app.post("/v1beta/models/{model_and_action:path}")
    async def gemini_stream_tts(model_and_action: str, request: Request) -> Response:
        if not model_and_action.endswith(":streamGenerateContent"):
            return _error_response(404, "not found")

        started = time.perf_counter()
        try:
            raw_body = await request.body()
            body = json.loads(raw_body or b"{}")
            text, requested_voice = parse_gemini_request(body)
        except (ValueError, UnicodeDecodeError):
            return _error_response(400, "invalid request body")

        if not text:
            return _error_response(400, "no text")
        if len(text) > cfg.max_chars:
            return _error_response(400, "text too long")

        if load_error is not None:
            return _error_response(503, f"local TTS failed to initialize: {load_error}")
        if not engine.ready:
            return _error_response(503, "local TTS is still loading")

        voice_label, kokoro_voice = resolve_voice(requested_voice)

        pcm_iter = engine.synthesize_pcm_chunks(text, kokoro_voice)
        try:
            first_pcm = await anext(pcm_iter)
            if not first_pcm:
                raise TtsEmptyAudioError("local TTS returned no audio")
        except StopAsyncIteration:
            logger.warning(
                "tts mode=%s voice=%s kokoro=%s chars=%d outcome=empty_audio",
                cfg.mode,
                voice_label,
                kokoro_voice,
                len(text),
            )
            return _error_response(502, "local TTS returned no audio")
        except TtsNotReadyError:
            with suppress(Exception):
                await pcm_iter.aclose()  # type: ignore[attr-defined]
            return _error_response(503, "local TTS is still loading")
        except TtsUnavailableError as exc:
            with suppress(Exception):
                await pcm_iter.aclose()  # type: ignore[attr-defined]
            logger.warning(
                "tts mode=%s voice=%s kokoro=%s chars=%d outcome=upstream_unavailable err=%s",
                cfg.mode,
                voice_label,
                kokoro_voice,
                len(text),
                exc,
            )
            return _error_response(503, "local TTS unavailable")
        except TtsUpstreamError as exc:
            with suppress(Exception):
                await pcm_iter.aclose()  # type: ignore[attr-defined]
            logger.warning(
                "tts mode=%s voice=%s kokoro=%s chars=%d outcome=upstream_%d",
                cfg.mode,
                voice_label,
                kokoro_voice,
                len(text),
                exc.status_code,
            )
            return _error_response(exc.status_code, str(exc))
        except ValueError as exc:
            with suppress(Exception):
                await pcm_iter.aclose()  # type: ignore[attr-defined]
            return _error_response(400, str(exc))
        except TtsEngineError as exc:
            with suppress(Exception):
                await pcm_iter.aclose()  # type: ignore[attr-defined]
            return _error_response(502, str(exc))

        first_ms = round((time.perf_counter() - started) * 1000, 1)

        async def sse_stream() -> AsyncIterator[bytes]:
            sent = 0
            outcome = "success"
            try:
                async with aclosing(pcm_iter):
                    yield sse_audio_event(first_pcm)
                    sent += len(first_pcm)
                    async for chunk in pcm_iter:
                        if chunk:
                            yield sse_audio_event(chunk)
                            sent += len(chunk)
            except asyncio.CancelledError:
                outcome = "client_gone"
                raise
            except Exception as exc:
                outcome = f"stream_error:{type(exc).__name__}"
                logger.warning(
                    "tts stream error mode=%s voice=%s err=%s",
                    cfg.mode,
                    voice_label,
                    exc,
                )
            finally:
                logger.info(
                    "tts mode=%s voice=%s kokoro=%s chars=%d audio_s=%.2f first_ms=%.1f total_ms=%.1f outcome=%s",
                    cfg.mode,
                    voice_label,
                    kokoro_voice,
                    len(text),
                    sent / (2 * SAMPLE_RATE),
                    first_ms,
                    (time.perf_counter() - started) * 1000,
                    outcome,
                )

        return StreamingResponse(
            sse_stream(),
            status_code=200,
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache"},
        )

    @app.post("/v1/audio/speech")
    async def openai_speech(request: Request) -> Response:
        try:
            raw_body = await request.body()
            body = json.loads(raw_body or b"{}")
            if not isinstance(body, dict):
                raise ValueError("body must be JSON object")
        except (ValueError, UnicodeDecodeError):
            return _error_response(400, "invalid request body")

        text = str(body.get("input") or "").strip()
        if not text:
            return _error_response(400, "no text")
        if len(text) > cfg.max_chars:
            return _error_response(400, "text too long")

        response_format = str(body.get("response_format") or "pcm").strip().lower()
        if response_format not in {"pcm", "wav"}:
            return _error_response(400, f"unsupported response_format={response_format!r}; use 'pcm' or 'wav'")

        speed_raw = body.get("speed")
        speed: Optional[float] = None
        if speed_raw is not None:
            try:
                speed = float(speed_raw)
            except (TypeError, ValueError):
                return _error_response(400, "invalid speed")
            if not 0.5 <= speed <= 2.0:
                return _error_response(400, "speed must be between 0.5 and 2.0")

        if load_error is not None:
            return _error_response(503, f"local TTS failed to initialize: {load_error}")
        if not engine.ready:
            return _error_response(503, "local TTS is still loading")

        _, kokoro_voice = resolve_voice(body.get("voice"))
        pcm_iter = engine.synthesize_pcm_chunks(text, kokoro_voice, speed=speed)
        try:
            first_pcm = await anext(pcm_iter)
            if not first_pcm:
                raise TtsEmptyAudioError("local TTS returned no audio")
        except StopAsyncIteration:
            return _error_response(502, "local TTS returned no audio")
        except TtsNotReadyError:
            with suppress(Exception):
                await pcm_iter.aclose()  # type: ignore[attr-defined]
            return _error_response(503, "local TTS is still loading")
        except TtsUnavailableError:
            with suppress(Exception):
                await pcm_iter.aclose()  # type: ignore[attr-defined]
            return _error_response(503, "local TTS unavailable")
        except TtsUpstreamError as exc:
            with suppress(Exception):
                await pcm_iter.aclose()  # type: ignore[attr-defined]
            return _error_response(exc.status_code, str(exc))
        except ValueError as exc:
            with suppress(Exception):
                await pcm_iter.aclose()  # type: ignore[attr-defined]
            return _error_response(400, str(exc))

        if response_format == "wav":
            parts = [first_pcm]
            async with aclosing(pcm_iter):
                async for chunk in pcm_iter:
                    if chunk:
                        parts.append(chunk)
            wav_bytes = pcm_to_wav(b"".join(parts))
            return Response(content=wav_bytes, status_code=200, media_type="audio/wav")

        async def pcm_stream() -> AsyncIterator[bytes]:
            async with aclosing(pcm_iter):
                yield first_pcm
                async for chunk in pcm_iter:
                    if chunk:
                        yield chunk

        return StreamingResponse(pcm_stream(), status_code=200, media_type="audio/pcm")

    return app


def main() -> None:
    cfg = TtsConfig.from_env()
    app = create_app(cfg)
    uvicorn.run(
        app,
        host=cfg.host,
        port=cfg.port,
        log_level="warning",
        access_log=False,
    )


if __name__ == "__main__":
    main()
