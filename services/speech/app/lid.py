from __future__ import annotations

import logging
import math
import threading
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

import httpx
import numpy as np

from .audio import TARGET_SAMPLE_RATE, decode_mono_float32
from .config import SpeechConfig

logger = logging.getLogger("speech.lid")

MAX_SECONDS = 30.0
MIN_SECONDS = 1.0
LONG_THRESHOLD = 0.985
SHORT_THRESHOLD = 0.985
MAX_UPLOAD_BYTES = 16 * 1024 * 1024

PARAKEET_LANGUAGES = frozenset(
    "bg hr cs da nl en et fi fr de el hu it lt lv mt pl pt ro ru sk sl es sv uk".split()
)
_WHISPER_ALIASES = {"iw": "he", "jw": "jv", "yue": "zh"}
MODEL_IDS = {"whisper-base": "openai/whisper-base"}


@dataclass(frozen=True)
class LanguageVerdict:
    route: str
    p_supported: float
    language: str
    language_probability: float
    audio_seconds: float
    threshold: float
    model: str

    def as_dict(self) -> Dict[str, Any]:
        return {
            "route": self.route,
            "p_supported": round(self.p_supported, 6),
            "language": self.language,
            "language_probability": round(self.language_probability, 6),
            "audio_seconds": round(self.audio_seconds, 3),
            "threshold": self.threshold,
            "model": self.model,
        }


def threshold_for(seconds: float) -> float:
    return LONG_THRESHOLD if seconds >= 6.0 else SHORT_THRESHOLD


def decide(
    probabilities: Dict[str, float],
    audio_seconds: float,
    model: str,
    threshold: float = LONG_THRESHOLD,
) -> LanguageVerdict:
    finite = {k: v for k, v in probabilities.items() if isinstance(v, float) and math.isfinite(v) and v >= 0}
    p_supported = min(1.0, sum(v for k, v in finite.items() if k in PARAKEET_LANGUAGES))
    top = max(finite, key=lambda k: finite[k]) if finite else "und"
    top_p = finite.get(top, 0.0)
    parakeet = audio_seconds >= MIN_SECONDS and p_supported >= threshold
    return LanguageVerdict(
        route="parakeet" if parakeet else "multilingual",
        p_supported=p_supported,
        language=top,
        language_probability=top_p,
        audio_seconds=audio_seconds,
        threshold=threshold,
        model=model,
    )


class LanguageDetector:
    """Whisper-base language-token gate (with optional external forwarding)."""

    def __init__(self, config: SpeechConfig) -> None:
        self.config = config
        self._lock = threading.Lock()
        self._client: Optional[httpx.Client] = None
        self._torch: Any = None
        self._device: str = "cpu"
        self._dtype: Any = None
        self._extractor: Any = None
        self._model: Any = None
        self._token_ids: Any = None
        self._labels: List[str] = []
        self._start: Any = None
        self.model_key = config.lid_model
        self.ready = False

    def load(self) -> None:
        if self.config.lid_external_url:
            self._client = httpx.Client(timeout=httpx.Timeout(connect=5.0, read=15.0, write=10.0, pool=5.0))
            self.ready = True
            logger.info("LID configured in external mode: %s", self.config.lid_external_url)
            return

        import torch
        from transformers import WhisperFeatureExtractor, WhisperForConditionalGeneration, WhisperTokenizer
        from transformers.models.whisper.tokenization_whisper import LANGUAGES

        repo = MODEL_IDS.get(self.config.lid_model, self.config.lid_model)
        if self.config.lid_device == "auto":
            device = "cuda" if torch.cuda.is_available() else "cpu"
        else:
            device = self.config.lid_device

        dtype = torch.float16 if device.startswith("cuda") else torch.float32
        extractor = WhisperFeatureExtractor.from_pretrained(repo)
        tokenizer = WhisperTokenizer.from_pretrained(repo)
        model = WhisperForConditionalGeneration.from_pretrained(repo, torch_dtype=dtype).to(device).eval()

        codes = sorted(LANGUAGES.keys())
        self._torch = torch
        self._device = device
        self._dtype = dtype
        self._extractor = extractor
        self._model = model
        self._token_ids = torch.tensor(
            tokenizer.convert_tokens_to_ids([f"<|{code}|>" for code in codes]),
            device=device,
        )
        self._labels = [_WHISPER_ALIASES.get(code, code) for code in codes]
        self._start = torch.tensor([[tokenizer.convert_tokens_to_ids("<|startoftranscript|>")]], device=device)
        self.ready = True
        logger.info("Loaded LID model %s (%s) on %s", self.config.lid_model, repo, device)

    def close(self) -> None:
        if self._client is not None:
            self._client.close()
            self._client = None

    def detect_bytes(self, data: bytes, filename: str = "language.wav") -> Dict[str, Any]:
        if self.config.lid_external_url:
            assert self._client is not None
            resp = self._client.post(
                f"{self.config.lid_external_url}/v2/language",
                files={"file": (filename, data, "audio/wav")},
            )
            resp.raise_for_status()
            return resp.json()

        samples, sr = decode_mono_float32(data, target_sr=TARGET_SAMPLE_RATE, max_seconds=MAX_SECONDS)
        seconds = len(samples) / float(sr or TARGET_SAMPLE_RATE)
        threshold = self.config.lid_threshold
        if seconds < MIN_SECONDS:
            return decide({}, seconds, self.model_key, threshold=threshold).as_dict()

        if self._model is None:
            raise RuntimeError("LID model is not loaded")

        torch = self._torch
        features = self._extractor(samples, sampling_rate=TARGET_SAMPLE_RATE, return_tensors="pt").input_features
        with self._lock, torch.inference_mode():
            logits = self._model(
                input_features=features.to(self._device, dtype=self._dtype),
                decoder_input_ids=self._start,
            ).logits[0, -1]
            probs = torch.softmax(logits[self._token_ids].float(), -1).cpu().numpy()

        probabilities: Dict[str, float] = {}
        for idx, label in enumerate(self._labels):
            probabilities[label] = probabilities.get(label, 0.0) + float(probs[idx])
        return decide(probabilities, seconds, self.model_key, threshold=threshold).as_dict()
