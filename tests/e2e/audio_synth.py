"""Synthetic audio, firmware-3.0.21 packed Opus ring frames, and minimal PDF builders for E2E verification."""

from __future__ import annotations

import io
import struct
import subprocess
import wave
from typing import Iterable, List, Sequence, Tuple

import httpx

SAMPLE_RATE = 16_000
OPUS_FRAME_SAMPLES = 320  # 20 ms at 16 kHz (codec=opus_fs320)
OPUS_FRAME_PCM_BYTES = OPUS_FRAME_SAMPLES * 2
RING_RECORD_PAYLOAD_BYTES = 440
RING_RECORD_HEADER_BYTES = 4
RING_RECORD_TOTAL_BYTES = RING_RECORD_HEADER_BYTES + RING_RECORD_PAYLOAD_BYTES


def synthesize_tts_pcm16(
    tts_url: str,
    text: str,
    *,
    voice: str = "af_heart",
    speed: float = 1.0,
    timeout: float = 120.0,
) -> bytes:
    """Synthesize spoken English via the stack's tts-kokoro service and resample to 16 kHz mono PCM16."""
    resp = httpx.post(
        f"{tts_url.rstrip('/')}/v1/audio/speech",
        json={
            "model": "kokoro",
            "input": text,
            "voice": voice,
            "speed": speed,
            "response_format": "wav",
        },
        timeout=timeout,
    )
    resp.raise_for_status()
    return wav_bytes_to_pcm16_16k(resp.content)


def wav_bytes_to_pcm16_16k(wav_bytes: bytes) -> bytes:
    """Convert WAV bytes of any sample rate/channels into 16 kHz mono s16le PCM via ffmpeg."""
    proc = subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-loglevel",
            "error",
            "-i",
            "pipe:0",
            "-f",
            "s16le",
            "-ac",
            "1",
            "-ar",
            str(SAMPLE_RATE),
            "pipe:1",
        ],
        input=wav_bytes,
        capture_output=True,
        check=True,
    )
    return proc.stdout


def pcm16_to_wav_bytes(pcm: bytes, sample_rate: int = SAMPLE_RATE) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm)
    return buf.getvalue()


def silence_pcm16(seconds: float, sample_rate: int = SAMPLE_RATE) -> bytes:
    frames = max(0, int(round(seconds * sample_rate)))
    return bytes(frames * 2)


def stitch_utterances(
    tts_url: str,
    utterances: Sequence[Tuple[str, str]],
    *,
    gap_seconds: float = 0.8,
    lead_silence: float = 0.4,
    tail_silence: float = 0.6,
) -> bytes:
    """Synthesize a sequence of (voice, text) utterances separated by silence into 16 kHz mono PCM16."""
    parts: List[bytes] = []
    if lead_silence > 0:
        parts.append(silence_pcm16(lead_silence))
    gap = silence_pcm16(gap_seconds)
    for idx, (voice, text) in enumerate(utterances):
        if idx > 0 and gap:
            parts.append(gap)
        parts.append(synthesize_tts_pcm16(tts_url, text, voice=voice))
    if tail_silence > 0:
        parts.append(silence_pcm16(tail_silence))
    return b"".join(parts)


def encode_pcm16_to_opus_packets(pcm: bytes) -> List[bytes]:
    """Encode 16 kHz mono PCM16 into 20 ms Opus packets (opus_fs320)."""
    import opuslib

    encoder = opuslib.Encoder(SAMPLE_RATE, 1, opuslib.APPLICATION_VOIP)
    rem = len(pcm) % OPUS_FRAME_PCM_BYTES
    if rem:
        pcm = pcm + bytes(OPUS_FRAME_PCM_BYTES - rem)
    return [
        encoder.encode(pcm[i : i + OPUS_FRAME_PCM_BYTES], OPUS_FRAME_SAMPLES)
        for i in range(0, len(pcm), OPUS_FRAME_PCM_BYTES)
    ]


def build_wal_body(packets: Iterable[bytes]) -> bytes:
    """Build Omi sync WAL file body: repeated 4-byte LE length + packet payload."""
    return b"".join(struct.pack("<I", len(pkt)) + pkt for pkt in packets)


def build_pcm16_wal_body(pcm: bytes, chunk_ms: int = 100) -> bytes:
    """Build Omi PCM16 WAL file body: repeated 4-byte LE length + chunk_ms PCM frame."""
    step = SAMPLE_RATE * 2 * chunk_ms // 1000
    rem = len(pcm) % step
    if rem:
        pcm = pcm + bytes(step - rem)
    return b"".join(struct.pack("<I", step) + pcm[i : i + step] for i in range(0, len(pcm), step))


def pack_opus_ring_records(
    packets: Sequence[bytes],
    *,
    start_timestamp: int = 1_763_500_000,
    flush_tail: bool = True,
) -> Tuple[bytes, dict]:
    """Pack Opus packets into 444-byte firmware-3.0.21 ring records (4B BE ts + 440B payload).

    Reproduces the firmware write_to_storage() packer including the overflow carried-size-byte
    at storage_temp_data[buffer_offset] when adding the next packet would exceed 439 bytes.
    """
    records = bytearray()
    buf = bytearray(RING_RECORD_PAYLOAD_BYTES)
    offset = 0
    ts = start_timestamp
    overflow_records = 0

    def emit_record() -> None:
        nonlocal ts
        records.extend(struct.pack(">I", ts & 0xFFFFFFFF))
        records.extend(buf)
        ts += 1

    for pkt in packets:
        n = len(pkt)
        if n == 0 or n > 255:
            raise ValueError(f"Opus ring packet length out of 1..255 range: {n}")
        packet_size = n + 1
        if offset + packet_size > RING_RECORD_PAYLOAD_BYTES - 1:
            buf[offset] = n
            emit_record()
            overflow_records += 1
            buf[0] = n
            buf[1 : 1 + n] = pkt
            offset = packet_size
        elif offset + packet_size == RING_RECORD_PAYLOAD_BYTES - 1:
            buf[offset] = n
            buf[offset + 1 : offset + 1 + n] = pkt
            emit_record()
            buf = bytearray(RING_RECORD_PAYLOAD_BYTES)
            offset = 0
        else:
            buf[offset] = n
            buf[offset + 1 : offset + 1 + n] = pkt
            offset += packet_size

    dropped_in_ram = 0
    if offset > 0:
        if flush_tail:
            # Zero-terminate the remaining buffer so the final partial record unpacks cleanly.
            buf[offset:] = bytes(RING_RECORD_PAYLOAD_BYTES - offset)
            emit_record()
        else:
            o = 0
            while o < offset and buf[o]:
                dropped_in_ram += 1
                o += 1 + buf[o]

    stats = {
        "input_packets": len(packets),
        "records": len(records) // RING_RECORD_TOTAL_BYTES,
        "overflow_records": overflow_records,
        "dropped_in_ram": dropped_in_ram,
    }
    return bytes(records), stats


def unpack_opus_ring_records(records: bytes) -> List[bytes]:
    """Unpack 444-byte firmware-3.0.21 ring records into raw Opus packets.

    Stops walking a record when length == 0 or when (offset + 1 + length > 440), which safely
    ignores the firmware's carried overflow size byte and any stale tail bytes beyond it.
    """
    if len(records) % RING_RECORD_TOTAL_BYTES != 0:
        raise ValueError(
            f"Ring record buffer length {len(records)} is not a multiple of {RING_RECORD_TOTAL_BYTES}"
        )
    packets: List[bytes] = []
    for start in range(0, len(records), RING_RECORD_TOTAL_BYTES):
        payload = records[start + RING_RECORD_HEADER_BYTES : start + RING_RECORD_TOTAL_BYTES]
        o = 0
        while o < RING_RECORD_PAYLOAD_BYTES:
            pkt_len = payload[o]
            # Firmware write_to_storage() triggers overflow whenever offset + 1 + pkt_len > 439
            # (i.e. >= 440), writing a carried size byte at payload[offset] before flushing.
            if pkt_len == 0 or o + 1 + pkt_len >= RING_RECORD_PAYLOAD_BYTES:
                break
            packets.append(bytes(payload[o + 1 : o + 1 + pkt_len]))
            o += 1 + pkt_len
    return packets


def _pdf_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def make_text_pdf(lines: Sequence[str]) -> bytes:
    """Create a minimal valid single-page PDF 1.4 document with selectable Helvetica text."""
    stream_cmds = ["BT", "/F1 12 Tf", "50 740 Td", "16 TL"]
    for idx, line in enumerate(lines):
        escaped = _pdf_escape(line)
        stream_cmds.append(f"({escaped}) Tj" if idx == 0 else f"T* ({escaped}) Tj")
    stream_cmds.append("ET")
    stream_bytes = ("\n".join(stream_cmds) + "\n").encode("latin-1", "replace")

    objects = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>\nendobj\n",
        b"4 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
        b"5 0 obj\n<< /Length "
        + str(len(stream_bytes)).encode("ascii")
        + b" >>\nstream\n"
        + stream_bytes
        + b"endstream\nendobj\n",
    ]

    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for obj in objects:
        offsets.append(len(out))
        out.extend(obj)

    xref_offset = len(out)
    out.extend(f"xref\n0 {len(offsets)}\n".encode("ascii"))
    out.extend(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    out.extend(
        (
            f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\n"
            f"startxref\n{xref_offset}\n%%EOF\n"
        ).encode("ascii")
    )
    return bytes(out)
