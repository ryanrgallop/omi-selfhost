from __future__ import annotations

import logging
import os
import threading
from typing import Any, List, Optional

import httpx
import numpy as np

from .audio import TARGET_SAMPLE_RATE, decode_mono_float32, get_audio_duration_seconds
from .config import SpeechConfig

logger = logging.getLogger("speech.embedding")


class AudioTooShortError(ValueError):
    def __init__(self, min_duration: float, actual_duration: float) -> None:
        self.min_duration = min_duration
        self.actual_duration = actual_duration
        super().__init__(f"Audio too short: {actual_duration:.3f}s < {min_duration}s")


class SpeakerEmbedder:
    """WeSpeaker ResNet34-LM speaker embedding extractor (with optional external forwarding)."""

    def __init__(self, config: SpeechConfig) -> None:
        self.config = config
        self._inference: Any = None
        self._lock = threading.Lock()
        self._client: Optional[httpx.Client] = None
        self.ready = False

    def load(self) -> None:
        if self.config.embedding_external_url:
            self._client = httpx.Client(timeout=httpx.Timeout(connect=5.0, read=30.0, write=10.0, pool=5.0))
            self.ready = True
            logger.info("Speaker embedder configured in external mode: %s", self.config.embedding_external_url)
            return

        import torch
        from pyannote.audio import Inference, Model

        device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
        token = os.getenv("HF_TOKEN") or os.getenv("HUGGINGFACE_TOKEN") or None
        revision = self.config.embedding_model_revision or None
        model = Model.from_pretrained(
            self.config.embedding_model_id,
            revision=revision,
            token=token,
        )
        inference = Inference(model, window="whole")
        inference.to(device)
        self._inference = inference
        self.ready = True
        logger.info("Loaded speaker embedding model %s on %s", self.config.embedding_model_id, device)

    def close(self) -> None:
        if self._client is not None:
            self._client.close()
            self._client = None

    def embed_bytes(self, data: bytes, filename: str = "audio.wav") -> List[float]:
        duration = get_audio_duration_seconds(data)
        if duration > 0 and duration < self.config.min_embedding_audio_duration:
            raise AudioTooShortError(self.config.min_embedding_audio_duration, duration)

        if self.config.embedding_external_url:
            assert self._client is not None
            resp = self._client.post(
                f"{self.config.embedding_external_url}/v2/embedding",
                files={"file": (filename, data, "audio/wav")},
            )
            if resp.status_code == 422:
                detail = resp.json().get("detail", {})
                raise AudioTooShortError(
                    float(detail.get("min_duration", self.config.min_embedding_audio_duration)),
                    float(detail.get("actual_duration", duration)),
                )
            resp.raise_for_status()
            payload = resp.json()
            if isinstance(payload, list):
                return [float(x) for x in payload]
            return [float(x) for x in payload["embedding"]]

        samples, sr = decode_mono_float32(data, target_sr=TARGET_SAMPLE_RATE)
        actual_dur = len(samples) / float(sr or TARGET_SAMPLE_RATE)
        if actual_dur < self.config.min_embedding_audio_duration:
            raise AudioTooShortError(self.config.min_embedding_audio_duration, actual_dur)

        if self._inference is None:
            raise RuntimeError("Speaker embedding model is not loaded")

        import torch

        waveform = torch.from_numpy(np.ascontiguousarray(samples)).unsqueeze(0)
        with self._lock, torch.inference_mode():
            emb = self._inference({"waveform": waveform, "sample_rate": sr})
        arr = np.asarray(emb, dtype=np.float32).reshape(-1)
        return [float(x) for x in arr.tolist()]
