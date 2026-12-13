from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

DEFAULT_RELEASE_BASE = (
    "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0"
)
DEFAULT_MODEL_FILE = "kokoro-v1.0.int8.onnx"
DEFAULT_VOICES_FILE = "voices-v1.0.bin"


def normalize_external_speech_url(raw: str) -> str:
    url = raw.strip().rstrip("/")
    if not url:
        return ""
    if url.endswith("/audio/speech"):
        return url
    if url.endswith("/v1"):
        return f"{url}/audio/speech"
    return f"{url}/v1/audio/speech"


@dataclass(frozen=True)
class TtsConfig:
    host: str
    port: int
    mode: str
    external_url: str
    external_api_key: str
    external_model: str
    external_timeout_seconds: float
    external_voice_mix_sep: str
    cache_dir: Path
    model_path: Path
    voices_path: Path
    model_url: str
    voices_url: str
    speed: float
    max_chars: int
    max_concurrency: int

    @classmethod
    def from_env(cls) -> "TtsConfig":
        mode = os.getenv("TTS_MODE", "local").strip().lower()
        if mode not in {"local", "external"}:
            raise ValueError(f"Unsupported TTS_MODE={mode!r}; expected 'local' or 'external'")

        port_raw = os.getenv("TTS_PORT") or os.getenv("OMI_TTS_PORT") or "8095"
        external_raw = os.getenv("TTS_EXTERNAL_URL") or os.getenv("KOKORO_URL") or ""
        external_url = normalize_external_speech_url(external_raw)
        if mode == "external" and not external_url:
            raise ValueError("TTS_EXTERNAL_URL (or KOKORO_URL) is required when TTS_MODE=external")

        cache_dir = Path(os.getenv("KOKORO_CACHE_DIR", "/data/kokoro-cache"))
        model_file = os.getenv("KOKORO_MODEL_FILE", DEFAULT_MODEL_FILE).strip() or DEFAULT_MODEL_FILE
        voices_file = os.getenv("KOKORO_VOICES_FILE", DEFAULT_VOICES_FILE).strip() or DEFAULT_VOICES_FILE

        model_path_env = os.getenv("KOKORO_MODEL_PATH", "").strip()
        voices_path_env = os.getenv("KOKORO_VOICES_PATH", "").strip()
        model_path = Path(model_path_env) if model_path_env else cache_dir / model_file
        voices_path = Path(voices_path_env) if voices_path_env else cache_dir / voices_file

        model_url = (
            os.getenv("KOKORO_MODEL_URL", "").strip()
            or f"{DEFAULT_RELEASE_BASE}/{model_file}"
        )
        voices_url = (
            os.getenv("KOKORO_VOICES_URL", "").strip()
            or f"{DEFAULT_RELEASE_BASE}/{voices_file}"
        )

        speed = float(os.getenv("TTS_SPEED", "1.0"))
        if not 0.5 <= speed <= 2.0:
            raise ValueError(f"TTS_SPEED must be between 0.5 and 2.0, got {speed}")

        mix_sep = os.getenv("TTS_EXTERNAL_VOICE_MIX_SEP", ",").strip() or ","

        return cls(
            host=os.getenv("TTS_HOST", "0.0.0.0").strip() or "0.0.0.0",
            port=int(port_raw),
            mode=mode,
            external_url=external_url,
            external_api_key=os.getenv("TTS_EXTERNAL_API_KEY", "").strip(),
            external_model=(
                os.getenv("TTS_EXTERNAL_MODEL")
                or os.getenv("KOKORO_MODEL")
                or "kokoro"
            ).strip(),
            external_timeout_seconds=float(os.getenv("TTS_EXTERNAL_TIMEOUT_SECONDS", "120")),
            external_voice_mix_sep=mix_sep,
            cache_dir=cache_dir,
            model_path=model_path,
            voices_path=voices_path,
            model_url=model_url,
            voices_url=voices_url,
            speed=speed,
            max_chars=max(1, int(os.getenv("TTS_MAX_CHARS", "20000"))),
            max_concurrency=max(1, int(os.getenv("TTS_MAX_CONCURRENCY", "2"))),
        )
