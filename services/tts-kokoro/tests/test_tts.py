from __future__ import annotations

import base64
import io
import json
import os
import subprocess
import wave

import httpx
import numpy as np
import pytest

TTS_LOCAL_URL = os.environ["TTS_LOCAL_URL"].rstrip("/")
TTS_EXTERNAL_URL = os.environ["TTS_EXTERNAL_URL"].rstrip("/")
MOCK_TTS_URL = os.environ["MOCK_TTS_URL"].rstrip("/")

GEMINI_TTS_PATH = "/v1beta/models/gemini-3.8-flash-lite-tts:streamGenerateContent?alt=sse"
EXPECTED_MIME = "audio/L16;codec=pcm;rate=24000"
SAMPLE_RATE = 24_000


def build_gemini_payload(
    text: str,
    voice: str | None = "Charon",
    *,
    prebuilt: bool = False,
) -> dict:
    voice_cfg: dict = {}
    if voice is not None:
        if prebuilt:
            voice_cfg = {"prebuiltVoiceConfig": {"voiceName": voice}}
        else:
            voice_cfg = {"voice": voice}
    return {
        "contents": [
            {
                "role": "user",
                "parts": [
                    {
                        "text": text,
                        "speech_metadata": {"style": "Clear, friendly assistant voice."},
                    }
                ],
            }
        ],
        "generationConfig": {
            "responseModalities": ["AUDIO"],
            "speechConfig": {"voiceConfig": voice_cfg},
        },
    }


def parse_sse_pcm(response: httpx.Response) -> tuple[bytes, list[bytes]]:
    assert response.status_code == 200, f"Unexpected status {response.status_code}: {response.text}"
    assert response.headers.get("content-type", "").startswith("text/event-stream")
    chunks: list[bytes] = []
    data_lines: list[str] = []

    def flush() -> None:
        if not data_lines:
            return
        event = json.loads("\n".join(data_lines))
        data_lines.clear()
        candidates = event["candidates"]
        assert isinstance(candidates, list) and len(candidates) >= 1
        for cand in candidates:
            for part in cand["content"]["parts"]:
                inline = part["inlineData"]
                assert inline["mimeType"] == EXPECTED_MIME
                raw = base64.b64decode(inline["data"], validate=True)
                assert len(raw) > 0
                assert len(raw) % 2 == 0, "Each SSE PCM chunk must contain whole 16-bit samples"
                chunks.append(raw)

    for line in response.text.splitlines():
        if not line:
            flush()
        elif line.startswith("data:"):
            data_lines.append(line[5:].lstrip())
    flush()
    assert len(chunks) >= 1, "Expected at least one SSE audio event"
    return b"".join(chunks), chunks


def assert_valid_24khz_speech_pcm(pcm: bytes, *, min_duration_s: float = 0.4) -> np.ndarray:
    assert len(pcm) > 0
    assert len(pcm) % 2 == 0
    samples = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0
    duration_s = len(samples) / SAMPLE_RATE
    assert duration_s >= min_duration_s, f"Audio too short: {duration_s:.3f}s"
    rms = float(np.sqrt(np.mean(samples**2)))
    peak = float(np.max(np.abs(samples)))
    assert rms > 0.01, f"PCM RMS too quiet ({rms:.5f}); likely silence"
    assert peak > 0.05, f"PCM peak too quiet ({peak:.5f}); likely silence"
    assert np.isfinite(samples).all(), "PCM contains non-finite values"
    return samples


def transcode_pcm_to_mp3(pcm: bytes) -> bytes:
    proc = subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "s16le",
            "-ar",
            str(SAMPLE_RATE),
            "-ac",
            "1",
            "-i",
            "pipe:0",
            "-codec:a",
            "libmp3lame",
            "-b:a",
            "128k",
            "-f",
            "mp3",
            "pipe:1",
        ],
        input=pcm,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=True,
    )
    assert len(proc.stdout) > 512, "Expected non-trivial MP3 output from FFmpeg"
    return proc.stdout


def test_health_and_voices_both_modes():
    r_local = httpx.get(f"{TTS_LOCAL_URL}/health", timeout=10.0)
    assert r_local.status_code == 200
    body_local = r_local.json()
    assert body_local["status"] == "ok"
    assert body_local["ready"] is True
    assert body_local["mode"] == "local"
    assert body_local["voices"] == 30
    assert body_local["sample_rate"] == SAMPLE_RATE
    assert body_local["loaded_voices"] >= 27

    r_ext = httpx.get(f"{TTS_EXTERNAL_URL}/health", timeout=10.0)
    assert r_ext.status_code == 200
    body_ext = r_ext.json()
    assert body_ext["status"] == "ok"
    assert body_ext["ready"] is True
    assert body_ext["mode"] == "external"
    assert body_ext["voices"] == 30
    assert body_ext["sample_rate"] == SAMPLE_RATE

    r_voices = httpx.get(f"{TTS_LOCAL_URL}/voices", timeout=10.0)
    assert r_voices.status_code == 200
    vbody = r_voices.json()
    assert vbody["count"] == 30
    assert vbody["default"] == "Charon"
    assert vbody["voices"]["Charon"] == "am_michael"
    assert vbody["voices"]["Zubenelgenubi"] == "am_adam,bm_lewis"


@pytest.mark.parametrize(
    "voice,prebuilt",
    [
        ("Charon", False),        # Omi default US voice (am_michael)
        ("Gacrux", False),        # British voice (bf_emma)
        ("Zubenelgenubi", False), # Blended two-voice mix (am_adam,bm_lewis)
        ("Aoede", True),          # Gemini prebuiltVoiceConfig.voiceName schema
        ("UnknownVoice", False),  # Safe fallback to Charon
    ],
)
def test_local_kokoro_gemini_roundtrip_and_ffmpeg_mp3(voice: str, prebuilt: bool):
    payload = build_gemini_payload(
        "Hello from self hosted Omi text to speech.",
        voice=voice,
        prebuilt=prebuilt,
    )
    resp = httpx.post(
        f"{TTS_LOCAL_URL}{GEMINI_TTS_PATH}",
        json=payload,
        timeout=60.0,
    )
    pcm, _chunks = parse_sse_pcm(resp)
    assert_valid_24khz_speech_pcm(pcm, min_duration_s=0.6)
    mp3 = transcode_pcm_to_mp3(pcm)
    assert mp3[:3] == b"ID3" or (mp3[0] == 0xFF and (mp3[1] & 0xE0) == 0xE0)


def test_local_kokoro_distinct_voices_produce_distinct_audio():
    text = "Testing voice differentiation in Kokoro."
    r1 = httpx.post(
        f"{TTS_LOCAL_URL}{GEMINI_TTS_PATH}",
        json=build_gemini_payload(text, voice="Charon"),
        timeout=60.0,
    )
    r2 = httpx.post(
        f"{TTS_LOCAL_URL}{GEMINI_TTS_PATH}",
        json=build_gemini_payload(text, voice="Zephyr"),
        timeout=60.0,
    )
    pcm1, _ = parse_sse_pcm(r1)
    pcm2, _ = parse_sse_pcm(r2)
    assert_valid_24khz_speech_pcm(pcm1)
    assert_valid_24khz_speech_pcm(pcm2)
    assert pcm1 != pcm2


def test_local_openai_speech_endpoint_pcm_and_wav():
    r_pcm = httpx.post(
        f"{TTS_LOCAL_URL}/v1/audio/speech",
        json={"model": "kokoro", "input": "Short PCM check.", "voice": "Puck", "response_format": "pcm"},
        timeout=60.0,
    )
    assert r_pcm.status_code == 200
    assert_valid_24khz_speech_pcm(r_pcm.content, min_duration_s=0.4)

    r_wav = httpx.post(
        f"{TTS_LOCAL_URL}/v1/audio/speech",
        json={"model": "kokoro", "input": "Short WAV check.", "voice": "af_heart", "response_format": "wav"},
        timeout=60.0,
    )
    assert r_wav.status_code == 200
    assert r_wav.headers.get("content-type", "").startswith("audio/wav")
    with wave.open(io.BytesIO(r_wav.content), "rb") as wf:
        assert wf.getnchannels() == 1
        assert wf.getsampwidth() == 2
        assert wf.getframerate() == SAMPLE_RATE
        frames = wf.readframes(wf.getnframes())
    assert_valid_24khz_speech_pcm(frames, min_duration_s=0.4)


def test_local_validation_errors():
    r_empty = httpx.post(
        f"{TTS_LOCAL_URL}{GEMINI_TTS_PATH}",
        json=build_gemini_payload("   "),
        timeout=10.0,
    )
    assert r_empty.status_code == 400

    r_bad_json = httpx.post(
        f"{TTS_LOCAL_URL}{GEMINI_TTS_PATH}",
        content=b"{not-json",
        headers={"Content-Type": "application/json"},
        timeout=10.0,
    )
    assert r_bad_json.status_code == 400

    r_not_found = httpx.post(
        f"{TTS_LOCAL_URL}/v1beta/models/gemini-3.8-flash-lite-tts:generateContent",
        json=build_gemini_payload("Hello"),
        timeout=10.0,
    )
    assert r_not_found.status_code == 404

    r_too_long = httpx.post(
        f"{TTS_LOCAL_URL}{GEMINI_TTS_PATH}",
        json=build_gemini_payload("a" * 20_001),
        timeout=10.0,
    )
    assert r_too_long.status_code == 400


def test_external_mode_forwarding_alignment_and_errors():
    httpx.post(f"{MOCK_TTS_URL}/reset", timeout=5.0).raise_for_status()

    r_ok = httpx.post(
        f"{TTS_EXTERNAL_URL}{GEMINI_TTS_PATH}",
        json=build_gemini_payload("External forwarding check.", voice="Zubenelgenubi"),
        timeout=30.0,
    )
    pcm, chunks = parse_sse_pcm(r_ok)
    assert len(chunks) >= 2
    # Mock generates 0.75s at 24 kHz mono s16le = 36,000 bytes emitted across odd chunk boundaries.
    assert len(pcm) == int(0.75 * SAMPLE_RATE) * 2
    assert_valid_24khz_speech_pcm(pcm, min_duration_s=0.7)

    r_empty = httpx.post(
        f"{TTS_EXTERNAL_URL}{GEMINI_TTS_PATH}",
        json=build_gemini_payload("__EMPTY__", voice="Zephyr"),
        timeout=30.0,
    )
    assert r_empty.status_code == 502

    r_err = httpx.post(
        f"{TTS_EXTERNAL_URL}{GEMINI_TTS_PATH}",
        json=build_gemini_payload("__ERR_500__", voice="UnknownVoice"),
        timeout=30.0,
    )
    assert r_err.status_code == 500

    recorded = httpx.get(f"{MOCK_TTS_URL}/requests", timeout=5.0).json()["requests"]
    assert len(recorded) == 3

    assert recorded[0]["authorization"] == "Bearer test-tts-key"
    assert recorded[0]["body"] == {
        "model": "byo-kokoro-model",
        "input": "External forwarding check.",
        "voice": "am_adam,bm_lewis",
        "response_format": "pcm",
    }
    assert recorded[1]["body"]["voice"] == "af_heart"
    assert recorded[2]["body"]["voice"] == "am_michael"
