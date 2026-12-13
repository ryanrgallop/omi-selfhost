from __future__ import annotations

import asyncio
import io
import logging
import os
import wave
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, Optional

import httpx
import numpy as np

from .config import TtsConfig
from .voices import KNOWN_KOKORO_VOICES, format_external_voice, infer_lang

logger = logging.getLogger("tts.engine")

SAMPLE_RATE = 24_000
PCM_MIME = f"audio/L16;codec=pcm;rate={SAMPLE_RATE}"
CHUNK_BYTES = SAMPLE_RATE * 2 // 2  # 0.5 s of 24 kHz mono s16le PCM


class TtsEngineError(Exception):
    """Base error for synthesis failures before SSE headers are sent."""


class TtsNotReadyError(TtsEngineError):
    """Local Kokoro model has not finished loading."""


class TtsUnavailableError(TtsEngineError):
    """Upstream TTS endpoint could not be reached."""


class TtsUpstreamError(TtsEngineError):
    """Upstream TTS endpoint rejected the request with an HTTP error status."""

    def __init__(self, status_code: int, message: str = "upstream TTS error"):
        super().__init__(message)
        self.status_code = status_code if 400 <= status_code <= 599 else 502


class TtsEmptyAudioError(TtsEngineError):
    """TTS engine produced zero audio bytes."""


def float32_to_pcm16le(samples: np.ndarray) -> bytes:
    clipped = np.clip(np.asarray(samples, dtype=np.float32), -1.0, 1.0)
    return (clipped * 32767.0).astype("<i2").tobytes()


def pcm_to_wav(pcm: bytes, sample_rate: int = SAMPLE_RATE) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm)
    return buf.getvalue()


def _download_atomic(url: str, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f".{dest.name}.tmp.{os.getpid()}")
    logger.info("Downloading %s -> %s", url, dest)
    try:
        with httpx.stream("GET", url, follow_redirects=True, timeout=300.0) as resp:
            resp.raise_for_status()
            with open(tmp, "wb") as fh:
                for chunk in resp.iter_bytes(chunk_size=1024 * 256):
                    if chunk:
                        fh.write(chunk)
        os.replace(tmp, dest)
    except Exception:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
        raise


class LocalKokoroEngine:
    def __init__(self, cfg: TtsConfig):
        self.cfg = cfg
        self._kokoro: Any = None
        self._semaphore = asyncio.Semaphore(cfg.max_concurrency)
        self.ready = False
        self.loaded_voices: int = 0

    def load(self) -> None:
        from kokoro_onnx import Kokoro

        if not self.cfg.model_path.exists():
            _download_atomic(self.cfg.model_url, self.cfg.model_path)
        if not self.cfg.voices_path.exists():
            _download_atomic(self.cfg.voices_url, self.cfg.voices_path)

        kokoro = Kokoro(str(self.cfg.model_path), str(self.cfg.voices_path))
        available = set(kokoro.get_voices())
        missing = sorted(KNOWN_KOKORO_VOICES - available)
        if missing:
            raise RuntimeError(f"Voices file missing mapped Kokoro voices: {missing}")

        self._kokoro = kokoro
        self.loaded_voices = len(available)
        self.ready = True
        logger.info(
            "Loaded local Kokoro ONNX model=%s voices=%d",
            self.cfg.model_path.name,
            self.loaded_voices,
        )

    def _resolve_style(self, kokoro_voice: str) -> np.ndarray:
        assert self._kokoro is not None
        parts = [p.strip() for p in kokoro_voice.split(",") if p.strip()]
        if len(parts) == 1:
            return self._kokoro.get_voice_style(parts[0])
        styles = [self._kokoro.get_voice_style(p) for p in parts]
        return np.mean(styles, axis=0).astype(np.float32)

    async def synthesize_pcm_chunks(
        self,
        text: str,
        kokoro_voice: str,
        speed: Optional[float] = None,
    ) -> AsyncIterator[bytes]:
        if not self.ready or self._kokoro is None:
            raise TtsNotReadyError("local TTS model is not ready")

        use_speed = self.cfg.speed if speed is None else speed
        style = self._resolve_style(kokoro_voice)
        lang = infer_lang(kokoro_voice)

        async with self._semaphore:
            stream = self._kokoro.create_stream(
                text,
                voice=style,
                speed=use_speed,
                lang=lang,
            )
            async for samples, sr in stream:
                if sr != SAMPLE_RATE:
                    raise TtsEngineError(f"Unexpected Kokoro sample rate {sr}, expected {SAMPLE_RATE}")
                pcm = float32_to_pcm16le(samples)
                for offset in range(0, len(pcm), CHUNK_BYTES):
                    piece = pcm[offset : offset + CHUNK_BYTES]
                    if piece:
                        yield piece

    async def close(self) -> None:
        self._kokoro = None
        self.ready = False


class ExternalSpeechEngine:
    def __init__(self, cfg: TtsConfig):
        self.cfg = cfg
        self.ready = True
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(
                connect=10.0,
                read=cfg.external_timeout_seconds,
                write=30.0,
                pool=10.0,
            )
        )

    async def synthesize_pcm_chunks(
        self,
        text: str,
        kokoro_voice: str,
        speed: Optional[float] = None,
    ) -> AsyncIterator[bytes]:
        voice_param = format_external_voice(kokoro_voice, self.cfg.external_voice_mix_sep)
        payload: dict[str, Any] = {
            "model": self.cfg.external_model,
            "input": text,
            "voice": voice_param,
            "response_format": "pcm",
        }
        use_speed = self.cfg.speed if speed is None else speed
        if use_speed != 1.0:
            payload["speed"] = use_speed

        headers = {"Content-Type": "application/json"}
        if self.cfg.external_api_key:
            headers["Authorization"] = f"Bearer {self.cfg.external_api_key}"

        try:
            async with self._client.stream(
                "POST",
                self.cfg.external_url,
                json=payload,
                headers=headers,
            ) as resp:
                if resp.status_code >= 400:
                    await resp.aread()
                    raise TtsUpstreamError(
                        resp.status_code,
                        f"upstream TTS returned HTTP {resp.status_code}",
                    )
                carry = b""
                async for block in resp.aiter_bytes(chunk_size=CHUNK_BYTES):
                    if not block:
                        continue
                    data = carry + block
                    cut = len(data) - (len(data) % 2)
                    data, carry = data[:cut], data[cut:]
                    for offset in range(0, len(data), CHUNK_BYTES):
                        piece = data[offset : offset + CHUNK_BYTES]
                        if piece:
                            yield piece
        except TtsEngineError:
            raise
        except httpx.HTTPError as exc:
            raise TtsUnavailableError(f"local TTS unavailable: {type(exc).__name__}") from exc

    async def close(self) -> None:
        await self._client.aclose()
