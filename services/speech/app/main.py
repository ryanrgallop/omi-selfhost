from __future__ import annotations

import asyncio
import functools
import logging
import math
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from typing import Any, Dict, Optional

import uvicorn
from fastapi import FastAPI, File, Form, Query, Request, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, PlainTextResponse

from .audio import get_audio_duration_seconds
from .config import SpeechConfig
from .diarizer import diarize_segments
from .embedding import AudioTooShortError, SpeakerEmbedder
from .lid import MAX_UPLOAD_BYTES, LanguageDetector
from .queue import DecodeQueue, QueueTimeoutError
from .stream import StreamSession
from .stt import SpeechTranscriber, detect_language_from_text, parse_keyterms

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger("speech.main")

KEYTERMS_HEADER = "X-Omi-Lab-Keyterms"
TIMEOUT_HEADER = "X-Omi-STT-Timeout-Seconds"
LIVE_QUEUE_BUDGET_CAP_SECONDS = 8.0


def create_app(config: Optional[SpeechConfig] = None) -> FastAPI:
    cfg = config or SpeechConfig.from_env()
    transcriber = SpeechTranscriber(cfg) if cfg.mounts_stt else None
    embedder = SpeakerEmbedder(cfg) if (cfg.mounts_embedding or cfg.mounts_stt) else None
    lid = LanguageDetector(cfg) if cfg.mounts_lid else None
    decode_queue = DecodeQueue(max_concurrency=cfg.stt_max_concurrency, live_first=cfg.stt_live_first)

    stt_pool = ThreadPoolExecutor(max_workers=max(2, cfg.stt_max_concurrency + 1), thread_name_prefix="stt")
    embed_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="embed")
    lid_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="lid")
    lid_inflight = 0
    load_error: Optional[str] = None
    loader_task: Optional[asyncio.Task[None]] = None

    async def _load_models() -> None:
        nonlocal load_error
        loop = asyncio.get_running_loop()
        try:
            tasks = []
            if embedder is not None:
                tasks.append(loop.run_in_executor(embed_pool, embedder.load))
            if lid is not None:
                tasks.append(loop.run_in_executor(lid_pool, lid.load))
            if transcriber is not None:
                tasks.append(loop.run_in_executor(stt_pool, transcriber.load))
            if tasks:
                await asyncio.gather(*tasks)
            logger.info(
                "Speech service ready (role=%s, stt_mode=%s, lid=%s, embedding=%s)",
                cfg.role,
                cfg.stt_mode if cfg.mounts_stt else "off",
                cfg.mounts_lid,
                cfg.mounts_embedding,
            )
        except Exception as exc:
            load_error = f"{type(exc).__name__}: {exc}"
            logger.exception("Failed to initialize speech models: %s", exc)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        nonlocal loader_task
        loader_task = asyncio.create_task(_load_models())
        try:
            yield
        finally:
            if loader_task is not None and not loader_task.done():
                loader_task.cancel()
            if transcriber is not None:
                transcriber.close()
            if embedder is not None:
                embedder.close()
            if lid is not None:
                lid.close()
            stt_pool.shutdown(wait=False)
            embed_pool.shutdown(wait=False)
            lid_pool.shutdown(wait=False)

    app = FastAPI(title="omi-selfhost speech service", lifespan=lifespan)

    @app.get("/health")
    async def health() -> JSONResponse:
        stt_ok = (not cfg.mounts_stt) or (transcriber is not None and transcriber.ready)
        lid_ok = (not cfg.mounts_lid) or (lid is not None and lid.ready)
        emb_ok = (not cfg.mounts_embedding) or (embedder is not None and embedder.ready)
        ready = (load_error is None) and stt_ok and lid_ok and emb_ok
        status = "healthy" if ready else ("error" if load_error is not None else "loading")
        body: Dict[str, Any] = {
            "status": status,
            "ready": ready,
            "role": cfg.role,
            "stt_mode": cfg.stt_mode if cfg.mounts_stt else "disabled",
            "stt_model": cfg.stt_model if cfg.mounts_stt else None,
            "stt_device": transcriber.device if (cfg.mounts_stt and transcriber is not None) else None,
            "stt_compute_type": transcriber.compute_type if (cfg.mounts_stt and transcriber is not None) else None,
            "stt_cpu_threads": transcriber.cpu_threads if (cfg.mounts_stt and transcriber is not None) else None,
            "lid_enabled": cfg.mounts_lid,
            "embedding_enabled": cfg.mounts_embedding,
        }
        if load_error is not None:
            body["error"] = load_error
        return JSONResponse(status_code=200 if ready else 503, content=body)

    if cfg.mounts_stt:
        assert transcriber is not None

        def _duration_check(audio_bytes: bytes) -> Optional[JSONResponse]:
            if cfg.stt_max_file_duration_seconds <= 0:
                return None
            dur = get_audio_duration_seconds(audio_bytes)
            if dur > cfg.stt_max_file_duration_seconds:
                return JSONResponse(
                    status_code=413,
                    content={
                        "detail": f"Audio duration {dur:.1f}s exceeds limit ({cfg.stt_max_file_duration_seconds:.0f}s)"
                    },
                )
            return None

        @app.get("/batch/metrics")
        async def batch_metrics() -> Dict[str, Any]:
            return decode_queue.snapshot()

        @app.post("/v1/audio/transcriptions", response_model=None)
        async def openai_transcriptions(
            request: Request,
            file: UploadFile = File(...),
            language: str = Form("multi"),
            keyterms: Optional[str] = Form(None),
            prompt: Optional[str] = Form(None),
            response_format: str = Form("verbose_json"),
        ) -> Any:
            if not transcriber.ready:
                return JSONResponse(status_code=503, content={"detail": "STT model loading, try again shortly"})
            audio_bytes = await file.read()
            too_long = _duration_check(audio_bytes)
            if too_long is not None:
                return too_long

            terms = parse_keyterms(keyterms, url_encoded=False) or parse_keyterms(
                request.headers.get(KEYTERMS_HEADER), url_encoded=True
            )
            loop = asyncio.get_running_loop()

            async def _run() -> Dict[str, Any]:
                return await loop.run_in_executor(
                    stt_pool,
                    functools.partial(
                        transcriber.transcribe_bytes,
                        audio_bytes,
                        filename=file.filename or "audio.wav",
                        language=language,
                        keyterms=terms,
                        prompt=prompt,
                    ),
                )

            result = await decode_queue.run("backfill", _run)
            if response_format == "text":
                return PlainTextResponse(content=result.get("text", ""))
            return result

        @app.post("/v1/transcribe", response_model=None)
        async def transcribe_v1(request: Request, file: UploadFile = File(...)) -> Any:
            if not transcriber.ready:
                return JSONResponse(status_code=503, content={"detail": "STT model loading, try again shortly"})
            surface = request.headers.get("X-Omi-STT-Surface", "")
            lane = "live" if surface == "live-window" else "backfill"

            queue_deadline: Optional[float] = None
            if lane == "live":
                budget = LIVE_QUEUE_BUDGET_CAP_SECONDS
                raw_timeout = request.headers.get(TIMEOUT_HEADER)
                if raw_timeout is not None:
                    try:
                        supplied = float(raw_timeout)
                    except ValueError:
                        supplied = float("nan")
                    if not math.isfinite(supplied) or supplied <= 0:
                        return JSONResponse(status_code=400, content={"detail": f"Invalid {TIMEOUT_HEADER} budget"})
                    budget = min(budget, supplied)
                queue_deadline = time.monotonic() + budget

            audio_bytes = await file.read()
            too_long = _duration_check(audio_bytes)
            if too_long is not None:
                return too_long

            terms = parse_keyterms(request.headers.get(KEYTERMS_HEADER), url_encoded=True)
            loop = asyncio.get_running_loop()

            async def _run() -> Dict[str, Any]:
                return await loop.run_in_executor(
                    stt_pool,
                    functools.partial(
                        transcriber.transcribe_bytes,
                        audio_bytes,
                        filename=file.filename or "audio.wav",
                        language="multi",
                        keyterms=terms,
                    ),
                )

            try:
                result = await decode_queue.run(lane, _run, queue_deadline=queue_deadline)
            except QueueTimeoutError:
                return JSONResponse(
                    status_code=503,
                    content={"detail": "Queued transcription request expired", "error": "queue_timeout"},
                    headers={"X-Omi-STT-Error": "queue_timeout"},
                )

            return {"text": result.get("text", ""), "segments": result.get("segments", [])}

        @app.post("/v2/transcribe", response_model=None)
        async def transcribe_v2(
            request: Request,
            file: UploadFile = File(...),
            diarize: bool = Form(True),
            num_speakers: Optional[int] = Form(None, gt=0),
            min_speakers: Optional[int] = Form(None, gt=0),
            max_speakers: Optional[int] = Form(None, gt=0),
        ) -> Any:
            if not transcriber.ready:
                return JSONResponse(status_code=503, content={"detail": "STT model loading, try again shortly"})
            if min_speakers is not None and max_speakers is not None and min_speakers > max_speakers:
                return JSONResponse(
                    status_code=422,
                    content={"detail": f"min_speakers ({min_speakers}) cannot exceed max_speakers ({max_speakers})"},
                )
            if num_speakers is not None and (min_speakers is not None or max_speakers is not None):
                return JSONResponse(
                    status_code=422,
                    content={"detail": "num_speakers cannot be combined with min_speakers or max_speakers"},
                )

            audio_bytes = await file.read()
            too_long = _duration_check(audio_bytes)
            if too_long is not None:
                return too_long

            terms = parse_keyterms(request.headers.get(KEYTERMS_HEADER), url_encoded=True)
            loop = asyncio.get_running_loop()

            async def _run_stt() -> Dict[str, Any]:
                return await loop.run_in_executor(
                    stt_pool,
                    functools.partial(
                        transcriber.transcribe_bytes,
                        audio_bytes,
                        filename=file.filename or "audio.wav",
                        language="multi",
                        keyterms=terms,
                    ),
                )

            result = await decode_queue.run("backfill", _run_stt)
            if diarize:
                result = await loop.run_in_executor(
                    embed_pool,
                    functools.partial(
                        diarize_segments,
                        audio_bytes,
                        result,
                        embedder,
                        threshold=cfg.speaker_ahc_threshold,
                        max_speakers_cap=cfg.speaker_max_speakers,
                        num_speakers=num_speakers,
                        min_speakers=min_speakers,
                        max_speakers=max_speakers,
                    ),
                )
            else:
                for seg in result.get("segments", []):
                    seg["speaker"] = "SPEAKER_0"

            detected = result.get("language") or detect_language_from_text(result.get("text", ""))
            return {
                "text": result.get("text", ""),
                "segments": result.get("segments", []),
                "detected_language": detected,
            }

        @app.websocket("/v3/stream")
        async def stream_transcribe(
            websocket: WebSocket,
            sample_rate: int = Query(16000),
            vad_threshold: Optional[float] = Query(None),
            hangover_s: Optional[float] = Query(None),
        ) -> None:
            await websocket.accept()
            if not transcriber.ready:
                await websocket.close(code=1013, reason="service_not_ready")
                return

            session = StreamSession(
                transcriber=transcriber,
                embedder=embedder,
                speaker_threshold=cfg.speaker_ahc_threshold,
                max_speakers=cfg.speaker_max_speakers,
                sample_rate=sample_rate,
                vad_threshold=vad_threshold,
                hangover_s=hangover_s,
            )
            finalize_requested = False
            try:
                await websocket.send_json({"type": "ready"})
                while True:
                    try:
                        msg = await asyncio.wait_for(websocket.receive(), timeout=30.0)
                    except asyncio.TimeoutError:
                        continue
                    if msg.get("type") == "websocket.disconnect":
                        break
                    if "bytes" in msg and msg["bytes"]:
                        for seg in await session.feed(msg["bytes"]):
                            await websocket.send_json(seg)
                    elif "text" in msg and msg["text"] == "finalize":
                        finalize_requested = True
                        break
            except WebSocketDisconnect:
                pass
            except Exception as exc:
                logger.error("v3/stream error: %s", exc)
                try:
                    await websocket.close(code=1011, reason="stream_error")
                except Exception:
                    pass
            finally:
                try:
                    for seg in await session.flush():
                        await websocket.send_json(seg)
                    if finalize_requested:
                        await websocket.close(code=1000)
                except Exception:
                    pass
                finally:
                    session.cleanup()

    if cfg.mounts_lid:
        assert lid is not None

        @app.post("/v2/language", response_model=None)
        async def language_v2(file: UploadFile = File(...)) -> Any:
            nonlocal lid_inflight
            if not lid.ready:
                return JSONResponse(
                    status_code=503,
                    content={"detail": "Language gate unavailable", "error": "lid_unavailable"},
                )
            if lid_inflight >= cfg.lid_max_inflight:
                return JSONResponse(
                    status_code=503,
                    content={"detail": "Language gate busy", "error": "lid_busy"},
                )
            lid_inflight += 1
            loop = asyncio.get_running_loop()
            try:
                data = await file.read()
                if len(data) > MAX_UPLOAD_BYTES:
                    return JSONResponse(status_code=413, content={"detail": "Probe too large", "error": "too_large"})
                try:
                    return await loop.run_in_executor(
                        lid_pool,
                        lid.detect_bytes,
                        data,
                        file.filename or "language.wav",
                    )
                except Exception as exc:
                    logger.warning("LID failed for %s: %s", file.filename, exc)
                    return JSONResponse(status_code=422, content={"detail": "Unreadable audio", "error": "bad_audio"})
            finally:
                lid_inflight -= 1

    if cfg.mounts_embedding:
        assert embedder is not None

        @app.post("/v2/embedding", response_model=None)
        async def embedding_v2(file: UploadFile = File(...)) -> Any:
            if not embedder.ready:
                return JSONResponse(status_code=503, content={"detail": "Embedding model loading"})
            data = await file.read()
            loop = asyncio.get_running_loop()
            try:
                return await loop.run_in_executor(
                    embed_pool,
                    embedder.embed_bytes,
                    data,
                    file.filename or "audio.wav",
                )
            except AudioTooShortError as exc:
                return JSONResponse(
                    status_code=422,
                    content={
                        "detail": {
                            "error": "audio_too_short",
                            "min_duration": exc.min_duration,
                            "actual_duration": round(exc.actual_duration, 3),
                        }
                    },
                )

    return app


app = create_app()


def main() -> None:
    cfg = SpeechConfig.from_env()
    uvicorn.run(app, host=cfg.host, port=cfg.port, log_level="info")


if __name__ == "__main__":
    main()
