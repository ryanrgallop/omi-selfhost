from __future__ import annotations

import asyncio
import io
import json
import os
import subprocess
import tempfile
import time
import wave
from typing import Dict, List, Tuple
from urllib.parse import quote

import httpx
import numpy as np
import pytest
import soundfile as sf
import websockets
from scipy.spatial.distance import cosine

LOCAL_URL = os.environ.get("SPEECH_LOCAL_URL", "http://speech-local:8080").rstrip("/")
EXTERNAL_URL = os.environ.get("SPEECH_EXTERNAL_URL", "http://speech-external:8080").rstrip("/")
MOCK_STT_URL = os.environ.get("MOCK_STT_URL", "http://mock-external-stt:9001").rstrip("/")

SAMPLE_RATE = 16000
SILENCE_GAP_S = 0.6

TURNS: List[Tuple[str, str, str, str]] = [
    ("A", "en-us+m3", "40", "Did you get a chance to look at the listing on Maple Street?"),
    ("B", "en-us+f3", "65", "I did. The kitchen is great and the roof looks brand new."),
    ("A", "en-us+m3", "40", "Let us prepare a strong offer tonight and send it over tomorrow."),
    ("B", "en-us+f3", "65", "Perfect. Remind me to call the lender about the rate lock at ten."),
]


def _synth_espeak(voice: str, pitch: str, text: str) -> np.ndarray:
    with tempfile.NamedTemporaryFile(suffix=".wav") as tmp:
        subprocess.run(
            ["espeak-ng", "-v", voice, "-p", pitch, "-s", "145", "-w", tmp.name, text],
            check=True,
        )
        pcm = subprocess.run(
            [
                "ffmpeg",
                "-nostdin",
                "-loglevel",
                "error",
                "-i",
                tmp.name,
                "-f",
                "s16le",
                "-ac",
                "1",
                "-ar",
                str(SAMPLE_RATE),
                "pipe:1",
            ],
            capture_output=True,
            check=True,
        ).stdout
    return np.frombuffer(pcm, dtype=np.int16)


def _pcm16_to_wav(samples: np.ndarray) -> bytes:
    buf = io.BytesIO()
    sf.write(buf, samples, SAMPLE_RATE, format="WAV", subtype="PCM_16")
    return buf.getvalue()


@pytest.fixture(scope="module")
def two_speaker_audio() -> Dict[str, object]:
    gap = np.zeros(int(SILENCE_GAP_S * SAMPLE_RATE), dtype=np.int16)
    parts: List[np.ndarray] = []
    turn_clips: Dict[str, List[bytes]] = {"A": [], "B": []}
    turn_windows: List[Tuple[str, float, float]] = []
    cursor = 0.0

    for speaker, voice, pitch, text in TURNS:
        pcm = _synth_espeak(voice, pitch, text)
        dur = len(pcm) / float(SAMPLE_RATE)
        turn_clips[speaker].append(_pcm16_to_wav(pcm))
        turn_windows.append((speaker, cursor, cursor + dur))
        parts.extend([pcm, gap])
        cursor += dur + SILENCE_GAP_S

    full_pcm = np.concatenate(parts)
    short_wav = _pcm16_to_wav(np.zeros(int(0.2 * SAMPLE_RATE), dtype=np.int16))
    return {
        "full_wav": _pcm16_to_wav(full_pcm),
        "full_pcm": full_pcm.tobytes(),
        "turn_clips": turn_clips,
        "turn_windows": turn_windows,
        "short_wav": short_wav,
    }


@pytest.fixture(autouse=True)
def reset_mock():
    r = httpx.post(f"{MOCK_STT_URL}/_reset", timeout=10)
    r.raise_for_status()
    yield


@pytest.mark.parametrize(
    ("base_url", "expected_mode"),
    [
        (LOCAL_URL, "local"),
        (EXTERNAL_URL, "external"),
    ],
)
def test_health_and_batch_metrics(base_url: str, expected_mode: str):
    health = httpx.get(f"{base_url}/health", timeout=10)
    assert health.status_code == 200
    hdata = health.json()
    assert hdata["ready"] is True
    assert hdata["stt_mode"] == expected_mode
    assert hdata["lid_enabled"] is True
    assert hdata["embedding_enabled"] is True
    if expected_mode == "local":
        assert hdata["stt_device"] == "cpu"
        assert hdata["stt_compute_type"] == "int8"
        assert isinstance(hdata["stt_cpu_threads"], int) and hdata["stt_cpu_threads"] >= 1
    else:
        assert hdata["stt_device"] == "external"

    metrics = httpx.get(f"{base_url}/batch/metrics", timeout=10)
    assert metrics.status_code == 200
    mdata = metrics.json()
    for key in (
        "live_pending_requests",
        "live_oldest_pending_seconds",
        "backfill_pending_requests",
        "backfill_oldest_pending_seconds",
        "pending_requests",
    ):
        assert key in mdata
        assert mdata[key] >= 0


@pytest.mark.parametrize(
    ("base_url", "expected_mode"),
    [
        (LOCAL_URL, "local"),
        (EXTERNAL_URL, "external"),
    ],
)
def test_language_detection_gate(base_url: str, expected_mode: str, two_speaker_audio: Dict[str, object]):
    resp = httpx.post(
        f"{base_url}/v2/language",
        files={"file": ("probe.wav", two_speaker_audio["full_wav"], "audio/wav")},
        timeout=30,
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["language"] == "en"
    assert data["p_supported"] >= 0.97
    assert data["language_probability"] >= 0.5
    assert data["route"] in {"parakeet", "multilingual"}
    assert data["route"] == ("parakeet" if data["p_supported"] >= data["threshold"] else "multilingual")
    assert data["audio_seconds"] >= 1.0
    assert data["model"] == "whisper-base"

    # Short audio (< 1.0s) must safely route to multilingual without crashing.
    short = httpx.post(
        f"{base_url}/v2/language",
        files={"file": ("short.wav", two_speaker_audio["short_wav"], "audio/wav")},
        timeout=15,
    )
    assert short.status_code == 200
    assert short.json()["route"] == "multilingual"

    bad = httpx.post(
        f"{base_url}/v2/language",
        files={"file": ("bad.wav", b"not-audio", "audio/wav")},
        timeout=15,
    )
    assert bad.status_code == 422


@pytest.mark.parametrize(
    ("base_url", "expected_mode"),
    [
        (LOCAL_URL, "local"),
        (EXTERNAL_URL, "external"),
    ],
)
def test_speaker_embedding_cosine_separation(base_url: str, expected_mode: str, two_speaker_audio: Dict[str, object]):
    clips = two_speaker_audio["turn_clips"]

    def _embed(wav: bytes) -> np.ndarray:
        r = httpx.post(
            f"{base_url}/v2/embedding",
            files={"file": ("turn.wav", wav, "audio/wav")},
            timeout=30,
        )
        assert r.status_code == 200, r.text
        vec = np.asarray(r.json(), dtype=np.float32)
        assert vec.ndim == 1 and vec.size == 256
        assert np.all(np.isfinite(vec))
        return vec

    a1, a2 = _embed(clips["A"][0]), _embed(clips["A"][1])
    b1, b2 = _embed(clips["B"][0]), _embed(clips["B"][1])

    same_distances = [cosine(a1, a2), cosine(b1, b2)]
    diff_distances = [cosine(a1, b1), cosine(a1, b2), cosine(a2, b1), cosine(a2, b2)]

    assert max(same_distances) < min(diff_distances), (
        f"Expected same-speaker cosine distance < diff-speaker ({same_distances=} vs {diff_distances=})"
    )
    assert (sum(diff_distances) / len(diff_distances)) - (sum(same_distances) / len(same_distances)) > 0.15

    too_short = httpx.post(
        f"{base_url}/v2/embedding",
        files={"file": ("short.wav", two_speaker_audio["short_wav"], "audio/wav")},
        timeout=15,
    )
    assert too_short.status_code == 422
    assert too_short.json()["detail"]["error"] == "audio_too_short"


@pytest.mark.parametrize(
    ("base_url", "expected_mode"),
    [
        (LOCAL_URL, "local"),
        (EXTERNAL_URL, "external"),
    ],
)
def test_transcription_and_diarization_two_speakers(
    base_url: str, expected_mode: str, two_speaker_audio: Dict[str, object]
):
    keyterms_header = quote(json.dumps(["Maple Street", "Omi"]))

    # 1. Window lane (/v1/transcribe)
    audio_seconds = len(two_speaker_audio["full_pcm"]) / float(SAMPLE_RATE * 2)
    t_v1 = time.monotonic()
    v1 = httpx.post(
        f"{base_url}/v1/transcribe",
        files={"file": ("dialogue.wav", two_speaker_audio["full_wav"], "audio/wav")},
        headers={
            "X-Omi-STT-Surface": "live-window",
            "X-Omi-STT-Timeout-Seconds": "8.0",
            "X-Omi-Lab-Keyterms": keyterms_header,
        },
        timeout=60,
    )
    v1_elapsed = time.monotonic() - t_v1
    assert v1.status_code == 200, v1.text
    v1_data = v1.json()
    assert len(v1_data["text"].strip()) > 15
    assert len(v1_data["segments"]) >= 2

    # 2. Prerecorded + diarized (/v2/transcribe)
    t_v2 = time.monotonic()
    v2 = httpx.post(
        f"{base_url}/v2/transcribe",
        files={"file": ("dialogue.wav", two_speaker_audio["full_wav"], "audio/wav")},
        data={"diarize": "true", "num_speakers": "2"},
        headers={"X-Omi-Lab-Keyterms": keyterms_header},
        timeout=60,
    )
    v2_elapsed = time.monotonic() - t_v2
    assert v2.status_code == 200, v2.text
    if expected_mode == "local":
        v1_rtf = v1_elapsed / audio_seconds
        v2_rtf = v2_elapsed / audio_seconds
        health = httpx.get(f"{base_url}/health", timeout=10).json()
        print(
            f"\n[CPU STT timing] model={health.get('stt_model')} "
            f"device={health.get('stt_device')} compute={health.get('stt_compute_type')} "
            f"threads={health.get('stt_cpu_threads')} audio={audio_seconds:.2f}s "
            f"v1_wall={v1_elapsed:.2f}s (RTF={v1_rtf:.2f}x) "
            f"v2_wall={v2_elapsed:.2f}s (RTF={v2_rtf:.2f}x)",
            flush=True,
        )
        assert v1_rtf < 1.0, (
            f"CPU live-window transcription slower than real-time: "
            f"{v1_elapsed:.2f}s for {audio_seconds:.2f}s audio (RTF={v1_rtf:.2f}x)"
        )
    v2_data = v2.json()
    text_lower = v2_data["text"].lower()
    assert any(word in text_lower for word in ("maple", "kitchen", "offer", "lender", "street")), (
        f"Unexpected transcript: {v2_data['text']!r}"
    )
    assert v2_data["detected_language"] == "en"

    segs = v2_data["segments"]
    assert len(segs) >= 4, f"Expected >= 4 segments for 4-turn dialogue, got {segs}"
    speakers = {seg["speaker"] for seg in segs}
    assert speakers == {"SPEAKER_0", "SPEAKER_1"}, f"Expected 2 diarized speakers, got {speakers} in {segs}"

    # Verify diarized labels align with true speakers A vs B by segment midpoint.
    windows = two_speaker_audio["turn_windows"]
    seg_by_true: Dict[str, set[str]] = {"A": set(), "B": set()}
    for seg in segs:
        mid = (float(seg["start"]) + float(seg["end"])) / 2.0
        for true_spk, w_start, w_end in windows:
            if w_start - 0.25 <= mid <= w_end + 0.25:
                seg_by_true[true_spk].add(seg["speaker"])
                break
    assert seg_by_true["A"] and seg_by_true["B"]
    assert seg_by_true["A"].isdisjoint(seg_by_true["B"]), (
        f"Speakers overlapped across turns: {seg_by_true}"
    )

    if expected_mode == "external":
        rec = httpx.get(f"{MOCK_STT_URL}/_recorded", timeout=10).json()
        assert len(rec) >= 2
        assert all(call["authorization"] == "Bearer test-stt-key" for call in rec)
        assert all(call["keyterms"] == ["Maple Street", "Omi"] for call in rec)


@pytest.mark.parametrize(
    ("base_url", "expected_mode"),
    [
        (LOCAL_URL, "local"),
        (EXTERNAL_URL, "external"),
    ],
)
def test_websocket_stream_v3(base_url: str, expected_mode: str, two_speaker_audio: Dict[str, object]):
    ws_url = base_url.replace("http://", "ws://") + "/v3/stream?sample_rate=16000&hangover_s=0.4"
    clips = two_speaker_audio["turn_clips"]

    # Extract PCM16 bytes for turn A + 0.5s silence + turn B + 0.5s silence.
    def _wav_pcm(wav_bytes: bytes) -> bytes:
        with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
            return wf.readframes(wf.getnframes())

    silence = b"\x00\x00" * int(0.6 * SAMPLE_RATE)
    stream_pcm = _wav_pcm(clips["A"][0]) + silence + _wav_pcm(clips["B"][0]) + silence

    async def _run() -> List[dict]:
        received: List[dict] = []
        async with websockets.connect(ws_url, open_timeout=15, close_timeout=15) as ws:
            ready_msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
            assert ready_msg == {"type": "ready"}

            chunk_size = 3200  # 100 ms of 16 kHz PCM16
            for i in range(0, len(stream_pcm), chunk_size):
                await ws.send(stream_pcm[i : i + chunk_size])
                await asyncio.sleep(0.01)

            await ws.send("finalize")
            while True:
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=20)
                except websockets.ConnectionClosedOK:
                    break
                received.append(json.loads(raw))
        return received

    segments = asyncio.run(_run())
    assert len(segments) >= 2, f"Expected >= 2 streamed segments, got {segments}"
    for seg in segments:
        assert seg["text"].strip()
        assert seg["speaker"].startswith("SPEAKER_")
        assert seg["detected_language"]
