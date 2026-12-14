from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

import numpy as np
from scipy.cluster.hierarchy import fcluster, linkage

from .audio import ensure_pcm16_wav_16k, slice_wav_bytes
from .embedding import SpeakerEmbedder

logger = logging.getLogger("speech.diarizer")

MIN_SEGMENT_DURATION = 1.0
FALLBACK_MIN_SEGMENT_DURATION = 0.6


def _to_valid_vector(raw: Any) -> Optional[np.ndarray]:
    if raw is None:
        return None
    vec = np.asarray(raw, dtype=np.float32).reshape(-1)
    if vec.size == 0 or not bool(np.all(np.isfinite(vec))):
        return None
    if float(np.linalg.norm(vec)) <= 0.0:
        return None
    return vec


def _cut_to_count(tree: Any, count: int, total: int) -> List[int]:
    bounded = max(1, min(count, total))
    if bounded == 1:
        return [1] * total
    heights = np.sort(np.asarray(tree)[:, 2])
    cut = float(np.nextafter(heights[total - bounded], -np.inf))
    labels = [int(label) for label in fcluster(tree, t=cut, criterion="distance")]
    if len(set(labels)) != bounded:
        logger.warning("Speaker cut asked for %d clusters but produced %d", bounded, len(set(labels)))
    return labels


def cluster_embeddings(
    embeddings: List[np.ndarray],
    *,
    threshold: float = 0.55,
    max_speakers_cap: int = 20,
    num_speakers: Optional[int] = None,
    min_speakers: Optional[int] = None,
    max_speakers: Optional[int] = None,
) -> List[int]:
    total = len(embeddings)
    if total == 1:
        return [0]

    tree = linkage(np.vstack(embeddings), method="average", metric="cosine")

    if num_speakers is not None:
        return _cut_to_count(tree, num_speakers, total)

    labels = [int(label) for label in fcluster(tree, t=threshold, criterion="distance")]
    found = len(set(labels))

    if min_speakers is not None and found < min_speakers:
        labels = _cut_to_count(tree, min_speakers, total)
        found = len(set(labels))

    ceiling = max_speakers if max_speakers is not None else max_speakers_cap
    if found > ceiling:
        labels = _cut_to_count(tree, ceiling, total)

    return labels


def _assign_speaker_labels(
    segments: List[Dict[str, Any]],
    embedded_indices: List[int],
    labels: List[int],
) -> None:
    ordinals: Dict[int, int] = {}
    for label in labels:
        if label not in ordinals:
            ordinals[label] = len(ordinals)

    speaker_by_seg = {index: ordinals[label] for index, label in zip(embedded_indices, labels)}
    spans = [(float(segments[idx]["start"]), float(segments[idx]["end"])) for idx in embedded_indices]

    for index, seg in enumerate(segments):
        if index in speaker_by_seg:
            seg["speaker"] = f"SPEAKER_{speaker_by_seg[index]}"
            continue
        seg_start = float(seg["start"])
        seg_end = float(seg["end"])
        seg_center = (seg_start + seg_end) / 2.0

        def _distance_key(k: int) -> tuple[float, float]:
            e_start, e_end = spans[k]
            gap = max(0.0, seg_start - e_end, e_start - seg_end)
            return (gap, abs((e_start + e_end) / 2.0 - seg_center))

        nearest = min(range(len(spans)), key=_distance_key)
        seg["speaker"] = f"SPEAKER_{speaker_by_seg[embedded_indices[nearest]]}"


def diarize_segments(
    audio_bytes: bytes,
    result: Dict[str, Any],
    embedder: Optional[SpeakerEmbedder],
    *,
    threshold: float = 0.55,
    max_speakers_cap: int = 20,
    num_speakers: Optional[int] = None,
    min_speakers: Optional[int] = None,
    max_speakers: Optional[int] = None,
) -> Dict[str, Any]:
    segments: List[Dict[str, Any]] = result.get("segments", [])
    for seg in segments:
        seg["speaker"] = "SPEAKER_0"

    if not segments or embedder is None or not embedder.ready:
        return result

    wav_bytes = ensure_pcm16_wav_16k(audio_bytes)

    embeddings: List[np.ndarray] = []
    embedded_indices: List[int] = []

    has_long_segment = any(
        float(seg.get("end", 0.0)) - float(seg.get("start", 0.0)) >= MIN_SEGMENT_DURATION for seg in segments
    )
    min_dur = MIN_SEGMENT_DURATION if has_long_segment else FALLBACK_MIN_SEGMENT_DURATION

    for index, seg in enumerate(segments):
        start = float(seg.get("start", 0.0))
        end = float(seg.get("end", start))
        if end - start < min_dur:
            continue
        try:
            seg_wav = slice_wav_bytes(wav_bytes, start, end)
            if len(seg_wav) < 1000:
                continue
            vec = _to_valid_vector(embedder.embed_bytes(seg_wav, filename=f"seg_{index}.wav"))
            if vec is None:
                continue
            embeddings.append(vec)
            embedded_indices.append(index)
        except Exception as exc:
            logger.warning("Segment diarization failed for %.2f-%.2f: %s", start, end, exc)

    if not embeddings:
        return result

    try:
        labels = cluster_embeddings(
            embeddings,
            threshold=threshold,
            max_speakers_cap=max_speakers_cap,
            num_speakers=num_speakers,
            min_speakers=min_speakers,
            max_speakers=max_speakers,
        )
    except Exception as exc:
        logger.warning("Speaker clustering failed; defaulting to SPEAKER_0: %s", exc)
        return result

    _assign_speaker_labels(segments, embedded_indices, labels)
    return result
