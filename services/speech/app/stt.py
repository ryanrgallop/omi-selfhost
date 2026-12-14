from __future__ import annotations

import io
import json
import logging
import os
import threading
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import unquote

import httpx
from langdetect import detect as _langdetect_detect
from langdetect.lang_detect_exception import LangDetectException

from .audio import get_audio_duration_seconds
from .config import SpeechConfig

logger = logging.getLogger("speech.stt")

MAX_KEYTERMS = 100
MAX_KEYTERM_CHARS = 50
_AUTO_LANGUAGES = frozenset({"", "multi", "auto", "und", "unknown"})

_MODEL_ALIASES = {
    "whisper-large-v3-turbo": "large-v3-turbo",
    "whisper-large-v3": "large-v3",
    "whisper-large-v2": "large-v2",
    "whisper-large-v1": "large-v1",
    "whisper-large": "large-v3",
    "whisper-medium": "medium",
    "whisper-medium.en": "medium.en",
    "whisper-small": "small",
    "whisper-small.en": "small.en",
    "whisper-base": "base",
    "whisper-base.en": "base.en",
    "whisper-tiny": "tiny",
    "whisper-tiny.en": "tiny.en",
}

_LANGUAGE_NAME_TO_ISO = {
    "english": "en",
    "spanish": "es",
    "french": "fr",
    "german": "de",
    "italian": "it",
    "portuguese": "pt",
    "dutch": "nl",
    "polish": "pl",
    "russian": "ru",
    "ukrainian": "uk",
    "japanese": "ja",
    "chinese": "zh",
    "korean": "ko",
    "hindi": "hi",
    "arabic": "ar",
    "turkish": "tr",
    "vietnamese": "vi",
    "swedish": "sv",
    "danish": "da",
    "finnish": "fi",
    "czech": "cs",
    "greek": "el",
    "hungarian": "hu",
    "romanian": "ro",
}


def resolve_local_model_name(name: str) -> str:
    return _MODEL_ALIASES.get(name.strip().lower(), name.strip())


def resolve_external_transcriptions_url(base_or_url: str) -> str:
    clean = base_or_url.strip().rstrip("/")
    if clean.endswith("/v1/audio/transcriptions") or clean.endswith("/audio/transcriptions"):
        return clean
    if clean.endswith("/v1"):
        return f"{clean}/audio/transcriptions"
    return f"{clean}/v1/audio/transcriptions"


def normalize_language_code(raw: Optional[str]) -> Optional[str]:
    if raw is None:
        return None
    cleaned = raw.strip().lower()
    if cleaned in _AUTO_LANGUAGES:
        return None
    if cleaned in _LANGUAGE_NAME_TO_ISO:
        return _LANGUAGE_NAME_TO_ISO[cleaned]
    return cleaned.split("-")[0]


def detect_language_from_text(text: str) -> str:
    if not text or len(text.strip()) < 10:
        return "en"
    try:
        return str(_langdetect_detect(text))
    except LangDetectException:
        return "en"


def parse_keyterms(raw: Optional[str], *, url_encoded: bool = False) -> Tuple[str, ...]:
    if not raw:
        return ()
    text = unquote(raw) if url_encoded else raw
    try:
        parsed = json.loads(text)
    except ValueError:
        return ()
    if not isinstance(parsed, list):
        return ()
    clean = [item.strip() for item in parsed if isinstance(item, str)]
    return tuple(dict.fromkeys(t for t in clean if t and len(t) <= MAX_KEYTERM_CHARS))[:MAX_KEYTERMS]


def _normalize_words(raw_words: Any) -> List[Dict[str, Any]]:
    if not isinstance(raw_words, list):
        return []
    words: List[Dict[str, Any]] = []
    for item in raw_words:
        if not isinstance(item, dict):
            continue
        token = str(item.get("text") or item.get("word") or "").strip()
        if not token:
            continue
        try:
            start = float(item["start"])
            end = float(item["end"])
        except (KeyError, TypeError, ValueError):
            continue
        if 0 < end - start <= 2.0:
            words.append({"text": token, "start": round(start, 3), "end": round(end, 3)})
    return words


def _normalize_external_payload(data: Dict[str, Any], duration_fallback: float) -> Dict[str, Any]:
    text = str(data.get("text") or "").strip()
    segments: List[Dict[str, Any]] = []
    raw_segments = data.get("segments")
    if isinstance(raw_segments, list):
        for seg in raw_segments:
            if not isinstance(seg, dict):
                continue
            seg_text = str(seg.get("text") or seg.get("segment") or "").strip()
            if not seg_text:
                continue
            start = float(seg.get("start") or 0.0)
            end = float(seg.get("end") or start)
            entry: Dict[str, Any] = {
                "text": seg_text,
                "start": round(start, 3),
                "end": round(end, 3),
            }
            words = _normalize_words(seg.get("words"))
            if words:
                entry["words"] = words
            segments.append(entry)

    if not segments and text:
        segments = [{"text": text, "start": 0.0, "end": round(max(0.0, duration_fallback), 3)}]

    lang = normalize_language_code(data.get("language") if isinstance(data.get("language"), str) else None)
    if not lang:
        lang = detect_language_from_text(text)

    return {"text": text, "segments": segments, "language": lang}


class SpeechTranscriber:
    """Unified STT engine supporting local faster-whisper and external OpenAI/MLX endpoints."""

    def __init__(self, config: SpeechConfig) -> None:
        self.config = config
        self._model: Any = None
        self._lock = threading.Lock()
        self._client: Optional[httpx.Client] = None
        self._external_url: str = ""
        self.device: Optional[str] = None
        self.compute_type: Optional[str] = None
        self.cpu_threads: Optional[int] = None
        self.ready = False

    def load(self) -> None:
        if self.config.stt_mode == "external":
            self._external_url = resolve_external_transcriptions_url(self.config.stt_external_url)
            self._client = httpx.Client(
                timeout=httpx.Timeout(
                    connect=5.0,
                    read=self.config.stt_external_timeout_seconds,
                    write=30.0,
                    pool=10.0,
                )
            )
            self.device = "external"
            self.compute_type = None
            self.cpu_threads = None
            self.ready = True
            logger.info("STT configured in external mode -> %s", self._external_url)
            return

        import ctranslate2
        from faster_whisper import WhisperModel

        device = self.config.stt_device
        if device == "auto":
            device = "cuda" if ctranslate2.get_cuda_device_count() > 0 else "cpu"

        compute_type = self.config.stt_compute_type
        if compute_type == "auto":
            compute_type = "float16" if device == "cuda" else "int8"

        model_id = resolve_local_model_name(self.config.stt_model)
        kwargs: Dict[str, Any] = {"device": device, "compute_type": compute_type}
        cpu_threads: Optional[int] = None
        if device == "cpu":
            # Image sets OMP_NUM_THREADS=1 to avoid BLAS oversubscription; default CTranslate2
            # explicitly to min(4, cpu_count) unless STT_CPU_THREADS overrides it.
            cpu_threads = (
                self.config.stt_cpu_threads
                if self.config.stt_cpu_threads > 0
                else min(4, max(1, os.cpu_count() or 1))
            )
            kwargs["cpu_threads"] = cpu_threads
        elif self.config.stt_cpu_threads > 0:
            cpu_threads = self.config.stt_cpu_threads
            kwargs["cpu_threads"] = cpu_threads

        self._model = WhisperModel(model_id, **kwargs)
        self.device = device
        self.compute_type = compute_type
        self.cpu_threads = cpu_threads
        self.ready = True
        logger.info(
            "Loaded local faster-whisper model %s (device=%s, compute=%s, cpu_threads=%s)",
            model_id,
            device,
            compute_type,
            cpu_threads,
        )

    def close(self) -> None:
        if self._client is not None:
            self._client.close()
            self._client = None

    def transcribe_bytes(
        self,
        audio_bytes: bytes,
        *,
        filename: str = "audio.wav",
        language: Optional[str] = None,
        keyterms: Tuple[str, ...] = (),
        prompt: Optional[str] = None,
    ) -> Dict[str, Any]:
        if self.config.stt_mode == "external":
            return self._transcribe_external(
                audio_bytes,
                filename=filename,
                language=language,
                keyterms=keyterms,
                prompt=prompt,
            )
        return self._transcribe_local(
            audio_bytes,
            language=language,
            keyterms=keyterms,
            prompt=prompt,
        )

    def _transcribe_local(
        self,
        audio_bytes: bytes,
        *,
        language: Optional[str],
        keyterms: Tuple[str, ...],
        prompt: Optional[str],
    ) -> Dict[str, Any]:
        if self._model is None:
            raise RuntimeError("Local STT model is not loaded")

        lang_code = normalize_language_code(language)
        kwargs: Dict[str, Any] = {
            "word_timestamps": True,
            "vad_filter": self.config.stt_vad_filter,
        }
        if lang_code:
            kwargs["language"] = lang_code
        if keyterms:
            kwargs["hotwords"] = ", ".join(keyterms)
        if prompt:
            kwargs["initial_prompt"] = prompt

        with self._lock:
            segments_iter, info = self._model.transcribe(io.BytesIO(audio_bytes), **kwargs)
            raw_segments = list(segments_iter)

        segments: List[Dict[str, Any]] = []
        text_parts: List[str] = []
        for seg in raw_segments:
            seg_text = (seg.text or "").strip()
            if not seg_text:
                continue
            text_parts.append(seg_text)
            words: List[Dict[str, Any]] = []
            for word in getattr(seg, "words", None) or []:
                token = (word.word or "").strip()
                start = float(word.start)
                end = float(word.end)
                if token and 0 < end - start <= 2.0:
                    words.append({"text": token, "start": round(start, 3), "end": round(end, 3)})
            entry: Dict[str, Any] = {
                "text": seg_text,
                "start": round(float(seg.start), 3),
                "end": round(float(seg.end), 3),
            }
            if words:
                entry["words"] = words
            segments.append(entry)

        full_text = " ".join(text_parts).strip()
        detected = normalize_language_code(getattr(info, "language", None)) or detect_language_from_text(full_text)
        return {
            "text": full_text,
            "segments": segments,
            "language": detected,
        }

    def _transcribe_external(
        self,
        audio_bytes: bytes,
        *,
        filename: str,
        language: Optional[str],
        keyterms: Tuple[str, ...],
        prompt: Optional[str],
    ) -> Dict[str, Any]:
        if self._client is None:
            raise RuntimeError("External STT client is not initialized")

        form: Dict[str, str] = {"response_format": "verbose_json"}
        if self.config.stt_model:
            form["model"] = self.config.stt_model
        lang_code = normalize_language_code(language)
        if lang_code:
            form["language"] = lang_code
        if keyterms:
            form["keyterms"] = json.dumps(list(keyterms))
        if prompt:
            form["prompt"] = prompt

        headers: Dict[str, str] = {}
        if self.config.stt_external_api_key:
            headers["Authorization"] = f"Bearer {self.config.stt_external_api_key}"

        resp = self._client.post(
            self._external_url,
            files={"file": (filename or "audio.wav", audio_bytes, "audio/wav")},
            data=form,
            headers=headers,
        )
        resp.raise_for_status()
        payload = resp.json()
        duration = get_audio_duration_seconds(audio_bytes)
        return _normalize_external_payload(payload, duration)
