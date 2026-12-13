from __future__ import annotations

import io
import json
import os
import wave
from typing import Any, Dict, List, Optional

import numpy as np
import uvicorn
from fastapi import FastAPI, File, Form, Request, UploadFile

app = FastAPI(title="mock-external-stt")

_RECORDED: List[Dict[str, Any]] = []

TURN_LINES = [
    "Did you get a chance to look at the listing on Maple Street?",
    "I did, the kitchen is great, and the roof was recently inspected.",
    "Let us prepare a strong offer tonight and send it over tomorrow.",
    "Perfect, remind me to call the lender about the rate lock at ten.",
]


def _split_speech_intervals(wav_bytes: bytes) -> List[tuple[float, float]]:
    """Detect non-silent intervals in a 16 kHz WAV so diarization gets real turn boundaries."""
    with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
        sr = wf.getframerate()
        pcm = wf.readframes(wf.getnframes())
    samples = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
    if not samples.size or sr <= 0:
        return []

    win = max(1, int(0.05 * sr))
    n_wins = len(samples) // win
    if n_wins == 0:
        return [(0.0, len(samples) / sr)]

    rms = np.sqrt(np.mean(samples[: n_wins * win].reshape(n_wins, win) ** 2, axis=1))
    active = rms > 0.015

    # Bridge short gaps (< 0.35s) inside a turn, split on >= 0.35s silence.
    min_gap_wins = max(1, int(0.35 / 0.05))
    smoothed = active.copy()
    i = 0
    while i < len(smoothed):
        if not smoothed[i]:
            j = i
            while j < len(smoothed) and not smoothed[j]:
                j += 1
            if i > 0 and j < len(smoothed) and (j - i) < min_gap_wins:
                smoothed[i:j] = True
            i = j
        else:
            i += 1

    intervals: List[tuple[float, float]] = []
    in_seg = False
    seg_start = 0
    for idx, flag in enumerate(smoothed):
        if flag and not in_seg:
            in_seg = True
            seg_start = idx
        elif not flag and in_seg:
            in_seg = False
            if (idx - seg_start) * 0.05 >= 0.4:
                intervals.append((round(seg_start * 0.05, 3), round(idx * 0.05, 3)))
    if in_seg and (len(smoothed) - seg_start) * 0.05 >= 0.4:
        intervals.append((round(seg_start * 0.05, 3), round(len(smoothed) * 0.05, 3)))
    return intervals


@app.get("/health")
def health() -> Dict[str, Any]:
    return {"status": "healthy", "ok": True}


@app.post("/_reset")
def reset() -> Dict[str, Any]:
    _RECORDED.clear()
    return {"ok": True}


@app.get("/_recorded")
def recorded() -> List[Dict[str, Any]]:
    return _RECORDED


@app.post("/v1/audio/transcriptions")
async def transcriptions(
    request: Request,
    file: UploadFile = File(...),
    model: Optional[str] = Form(None),
    language: Optional[str] = Form(None),
    keyterms: Optional[str] = Form(None),
    prompt: Optional[str] = Form(None),
    response_format: Optional[str] = Form(None),
) -> Dict[str, Any]:
    audio_bytes = await file.read()
    parsed_terms = json.loads(keyterms) if keyterms else []
    _RECORDED.append(
        {
            "authorization": request.headers.get("authorization"),
            "model": model,
            "language": language,
            "keyterms": parsed_terms,
            "prompt": prompt,
            "response_format": response_format,
            "bytes": len(audio_bytes),
        }
    )
    intervals = _split_speech_intervals(audio_bytes)
    if not intervals:
        intervals = [(0.0, 1.0)]

    segments = []
    for idx, (start, end) in enumerate(intervals):
        text = TURN_LINES[idx % len(TURN_LINES)]
        mid = round((start + end) / 2.0, 3)
        first_word = text.split()[0]
        rest = " ".join(text.split()[1:]) or text
        segments.append(
            {
                "text": text,
                "start": start,
                "end": end,
                "words": [
                    {"text": first_word, "start": start, "end": mid},
                    {"text": rest.split()[0], "start": mid, "end": end},
                ],
            }
        )

    return {
        "text": " ".join(s["text"] for s in segments),
        "language": language or "english",
        "segments": segments,
    }


if __name__ == "__main__":
    host = os.getenv("MOCK_HOST", "0.0.0.0")
    port = int(os.getenv("MOCK_PORT", "9001"))
    uvicorn.run(app, host=host, port=port, log_level="warning")
