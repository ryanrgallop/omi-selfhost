from __future__ import annotations

import io
import math
import subprocess
import wave
from typing import Tuple

import numpy as np
import soundfile as sf
from scipy.signal import resample_poly

TARGET_SAMPLE_RATE = 16000


def get_audio_duration_seconds(data: bytes) -> float:
    """Return audio duration in seconds from WAV or container bytes, or 0.0 on failure."""
    try:
        with wave.open(io.BytesIO(data), "rb") as wf:
            rate = wf.getframerate()
            if rate > 0:
                return wf.getnframes() / rate
    except (wave.Error, EOFError, OSError):
        pass
    try:
        info = sf.info(io.BytesIO(data))
        if info.samplerate > 0:
            return float(info.duration)
    except Exception:
        pass
    try:
        proc = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                "pipe:0",
            ],
            input=data,
            capture_output=True,
            timeout=15,
            check=True,
        )
        val = float(proc.stdout.decode("utf-8", errors="ignore").strip())
        return val if math.isfinite(val) and val > 0 else 0.0
    except Exception:
        return 0.0


def decode_mono_float32(data: bytes, target_sr: int = TARGET_SAMPLE_RATE, max_seconds: float | None = None) -> Tuple[np.ndarray, int]:
    """Decode arbitrary audio bytes into mono float32 samples at target_sr."""
    try:
        samples, sr = sf.read(io.BytesIO(data), dtype="float32", always_2d=False)
    except Exception:
        wav_bytes = transcode_to_wav_16k(data)
        samples, sr = sf.read(io.BytesIO(wav_bytes), dtype="float32", always_2d=False)

    arr = np.asarray(samples, dtype=np.float32)
    if arr.ndim == 2:
        arr = arr.mean(axis=1)
    if max_seconds is not None and max_seconds > 0 and sr > 0:
        arr = arr[: int(max_seconds * sr)]
    if sr != target_sr and arr.size:
        g = math.gcd(target_sr, int(sr))
        arr = resample_poly(arr, target_sr // g, int(sr) // g).astype(np.float32)
        sr = target_sr
    return arr, int(sr)


def transcode_to_wav_16k(data: bytes) -> bytes:
    """Convert audio bytes (any ffmpeg-supported format) into 16 kHz mono PCM16 WAV."""
    proc = subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-loglevel",
            "error",
            "-i",
            "pipe:0",
            "-f",
            "wav",
            "-acodec",
            "pcm_s16le",
            "-ac",
            "1",
            "-ar",
            str(TARGET_SAMPLE_RATE),
            "pipe:1",
        ],
        input=data,
        capture_output=True,
        timeout=60,
        check=True,
    )
    return proc.stdout


def ensure_pcm16_wav_16k(data: bytes) -> bytes:
    """Return 16 kHz mono PCM16 WAV bytes without invoking ffmpeg when already matching."""
    try:
        with wave.open(io.BytesIO(data), "rb") as wf:
            if wf.getnchannels() == 1 and wf.getsampwidth() == 2 and wf.getframerate() == TARGET_SAMPLE_RATE:
                return data
    except (wave.Error, EOFError, OSError):
        pass
    try:
        arr, sr = decode_mono_float32(data, target_sr=TARGET_SAMPLE_RATE)
        return float32_to_wav_bytes(arr, sr)
    except Exception:
        return transcode_to_wav_16k(data)


def float32_to_wav_bytes(samples: np.ndarray, sample_rate: int = TARGET_SAMPLE_RATE) -> bytes:
    """Encode float32 [-1, 1] samples into mono PCM16 WAV bytes."""
    clipped = np.clip(samples, -1.0, 1.0)
    pcm = (clipped * 32767.0).astype(np.int16).tobytes()
    return pcm16_to_wav_bytes(pcm, sample_rate=sample_rate)


def pcm16_to_wav_bytes(pcm: bytes, sample_rate: int = TARGET_SAMPLE_RATE) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm)
    return buf.getvalue()


def slice_wav_bytes(wav_bytes: bytes, start: float, end: float) -> bytes:
    """Slice [start, end] seconds out of a WAV byte buffer."""
    buf = io.BytesIO(wav_bytes)
    with wave.open(buf, "rb") as wf:
        sr = wf.getframerate()
        nch = wf.getnchannels()
        sw = wf.getsampwidth()
        total_frames = wf.getnframes()
        start_frame = max(0, min(int(start * sr), total_frames))
        end_frame = max(start_frame, min(int(end * sr), total_frames))
        wf.setpos(start_frame)
        pcm = wf.readframes(end_frame - start_frame)

    out = io.BytesIO()
    with wave.open(out, "wb") as wf:
        wf.setnchannels(nch)
        wf.setsampwidth(sw)
        wf.setframerate(sr)
        wf.writeframes(pcm)
    return out.getvalue()
