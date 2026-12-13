from __future__ import annotations

import asyncio
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional

import numpy as np

from .audio import pcm16_to_wav_bytes
from .embedding import SpeakerEmbedder
from .stt import SpeechTranscriber, detect_language_from_text

logger = logging.getLogger("speech.stream")

DEFAULT_SPEECH_THRESHOLD = 0.5
DEFAULT_HANGOVER_S = 0.8
MIN_SPEECH_DURATION_S = 0.5
MAX_SPEECH_DURATION_S = 30.0
MIN_EMBEDDING_AUDIO_S = 0.5

_vad_model: Any = None
_vad_lock = threading.Lock()
_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="speech-stream")


def _get_vad_model() -> Any:
    global _vad_model
    if _vad_model is not None:
        return _vad_model
    with _vad_lock:
        if _vad_model is not None:
            return _vad_model
        try:
            from silero_vad import load_silero_vad

            _vad_model = load_silero_vad()
            logger.info("Loaded silero-vad model")
        except Exception as exc:
            logger.warning("Failed to load silero-vad; falling back to RMS energy VAD: %s", exc)
            _vad_model = False
    return _vad_model


def _cosine_distance(a: np.ndarray, b: np.ndarray) -> float:
    na = float(np.linalg.norm(a))
    nb = float(np.linalg.norm(b))
    if na <= 0.0 or nb <= 0.0:
        return 1.0
    sim = float(np.dot(a, b) / (na * nb))
    return max(0.0, min(2.0, 1.0 - sim))


class StreamSession:
    """WebSocket /v3/stream session with VAD utterance segmentation and online speaker labeling."""

    def __init__(
        self,
        *,
        transcriber: SpeechTranscriber,
        embedder: Optional[SpeakerEmbedder],
        speaker_threshold: float = 0.55,
        max_speakers: int = 20,
        sample_rate: int = 16000,
        vad_threshold: Optional[float] = None,
        hangover_s: Optional[float] = None,
    ) -> None:
        self._transcriber = transcriber
        self._embedder = embedder
        self._speaker_threshold = speaker_threshold
        self._max_speakers = max_speakers
        self._sr = sample_rate if sample_rate in {8000, 16000} else 16000
        self._vad_threshold = vad_threshold if vad_threshold is not None else DEFAULT_SPEECH_THRESHOLD
        self._hangover_s = hangover_s if hangover_s is not None else DEFAULT_HANGOVER_S
        self._chunk_samples = 512 if self._sr == 16000 else 256
        self._chunk_bytes = self._chunk_samples * 2
        self._hangover_chunks = max(1, int(self._hangover_s / (self._chunk_samples / self._sr)))

        self._pcm_buf = bytearray()
        self._pending_audio = bytearray()
        self._is_speaking = False
        self._speech_start_s: Optional[float] = None
        self._silence_count = 0
        self._stream_offset_s = 0.0

        self._spk_centroids: List[np.ndarray] = []
        self._spk_counts: List[int] = []
        self._vad = _get_vad_model()

    def _is_speech(self, chunk: bytes) -> bool:
        if self._vad and self._vad is not False:
            try:
                import torch

                audio = torch.from_numpy(np.frombuffer(chunk, dtype=np.int16).astype(np.float32) / 32768.0)
                with torch.inference_mode():
                    prob = float(self._vad(audio, self._sr).item())
                return prob >= self._vad_threshold
            except Exception:
                pass
        samples = np.frombuffer(chunk, dtype=np.int16).astype(np.float32) / 32768.0
        rms = float(np.sqrt(np.mean(samples * samples))) if samples.size else 0.0
        return rms >= 0.015

    async def feed(self, data: bytes) -> List[Dict[str, Any]]:
        self._pcm_buf.extend(data)
        segments: List[Dict[str, Any]] = []
        chunk_dur = self._chunk_samples / float(self._sr)

        while len(self._pcm_buf) >= self._chunk_bytes:
            chunk = bytes(self._pcm_buf[: self._chunk_bytes])
            del self._pcm_buf[: self._chunk_bytes]

            if self._is_speech(chunk):
                if not self._is_speaking:
                    self._is_speaking = True
                    self._speech_start_s = self._stream_offset_s
                    self._silence_count = 0
                else:
                    self._silence_count = 0
                self._pending_audio.extend(chunk)
                pending_dur = len(self._pending_audio) / float(self._sr * 2)
                if pending_dur >= MAX_SPEECH_DURATION_S:
                    segments.extend(await self._transcribe_utterance())
                    self._pending_audio.clear()
                    self._speech_start_s = self._stream_offset_s + chunk_dur
            elif self._is_speaking:
                self._pending_audio.extend(chunk)
                self._silence_count += 1
                if self._silence_count >= self._hangover_chunks:
                    pending_dur = len(self._pending_audio) / float(self._sr * 2)
                    if pending_dur >= MIN_SPEECH_DURATION_S:
                        segments.extend(await self._transcribe_utterance())
                    self._pending_audio.clear()
                    self._is_speaking = False
                    self._speech_start_s = None
                    self._silence_count = 0

            self._stream_offset_s += chunk_dur

        return segments

    async def flush(self) -> List[Dict[str, Any]]:
        if not self._pending_audio or self._speech_start_s is None:
            return []
        dur = len(self._pending_audio) / float(self._sr * 2)
        if dur < MIN_SPEECH_DURATION_S:
            return []
        return await self._transcribe_utterance()

    def cleanup(self) -> None:
        self._pcm_buf.clear()
        self._pending_audio.clear()
        self._spk_centroids.clear()
        self._spk_counts.clear()

    def _assign_speaker(self, speech_pcm: bytes, rel_start: float, rel_end: float) -> int:
        if self._embedder is None or not self._embedder.ready:
            return 0
        if rel_end - rel_start < MIN_EMBEDDING_AUDIO_S:
            return 0
        start_byte = max(0, int(rel_start * self._sr) * 2)
        end_byte = min(len(speech_pcm), int(rel_end * self._sr) * 2)
        seg_pcm = speech_pcm[start_byte:end_byte]
        if len(seg_pcm) < int(MIN_EMBEDDING_AUDIO_S * self._sr * 2):
            return 0
        try:
            vec = np.asarray(
                self._embedder.embed_bytes(pcm16_to_wav_bytes(seg_pcm, self._sr), filename="stream_seg.wav"),
                dtype=np.float32,
            )
        except Exception:
            return 0
        if vec.size == 0 or float(np.linalg.norm(vec)) <= 0.0:
            return 0

        if not self._spk_centroids:
            self._spk_centroids.append(vec)
            self._spk_counts.append(1)
            return 0

        distances = [_cosine_distance(vec, c) for c in self._spk_centroids]
        best_idx = int(np.argmin(distances))
        if distances[best_idx] <= self._speaker_threshold or len(self._spk_centroids) >= self._max_speakers:
            n = self._spk_counts[best_idx]
            self._spk_centroids[best_idx] = (self._spk_centroids[best_idx] * n + vec) / float(n + 1)
            self._spk_counts[best_idx] = n + 1
            return best_idx

        self._spk_centroids.append(vec)
        self._spk_counts.append(1)
        return len(self._spk_centroids) - 1

    async def _transcribe_utterance(self) -> List[Dict[str, Any]]:
        speech_pcm = bytes(self._pending_audio)
        speech_start = self._speech_start_s if self._speech_start_s is not None else self._stream_offset_s
        wav_bytes = pcm16_to_wav_bytes(speech_pcm, self._sr)
        loop = asyncio.get_running_loop()
        result = await loop.run_in_executor(
            _executor,
            lambda: self._transcriber.transcribe_bytes(wav_bytes, filename="stream.wav"),
        )
        text = str(result.get("text") or "").strip()
        raw_segments = result.get("segments") or []
        if not raw_segments and text:
            dur = len(speech_pcm) / float(self._sr * 2)
            raw_segments = [{"text": text, "start": 0.0, "end": dur}]

        detected_lang = str(result.get("language") or "") or detect_language_from_text(text)
        output: List[Dict[str, Any]] = []
        for seg in raw_segments:
            seg_text = str(seg.get("text") or "").strip()
            if not seg_text:
                continue
            rel_start = float(seg.get("start") or 0.0)
            rel_end = float(seg.get("end") or rel_start)
            spk_idx = await loop.run_in_executor(_executor, self._assign_speaker, speech_pcm, rel_start, rel_end)
            output.append(
                {
                    "text": seg_text,
                    "start": round(speech_start + rel_start, 3),
                    "end": round(speech_start + rel_end, 3),
                    "speaker": f"SPEAKER_{spk_idx}",
                    "detected_language": detected_lang,
                }
            )
        return output
