"""Unified 6-proof end-to-end verification suite for omi-selfhost.

Runs inside the Compose network (typically via scripts/verify-stack.py) against a live
omi-selfhost stack using synthetic neural speech (tts-kokoro) and a mock or configured LLM.

Proofs:
1) Live /v4/listen -> finalized conversation (title, summary, memories, tasks)
2) Offline /v2/sync-local-files incl. packed Opus ring frame
3) Speaker enrolment + 2-speaker diarization -> wearer tasks
4) Typesense + Qdrant search across conversations, memories, tasks
5) Ask Omi chat + PDF attachment + Kokoro TTS reply
6) Daily summary + full account storage purge
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import re
import sys
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set
from urllib.parse import urlencode

import httpx
import websockets

sys.path.insert(0, str(Path(__file__).resolve().parent))
import audio_synth  # noqa: E402


@dataclass
class ProofResult:
    number: int
    name: str
    passed: bool
    elapsed_s: float
    details: Dict[str, Any] = field(default_factory=dict)
    error: Optional[str] = None


@dataclass
class SuiteContext:
    backend_url: str
    tts_url: str
    qdrant_url: str
    typesense_url: str
    typesense_api_key: str
    pinecone_index: str
    storage_root: Path
    firestore_project: str
    run_id: str
    email: str = ""
    password: str = ""
    uid: str = ""
    access_token: str = ""
    refresh_token: str = ""
    conversation_ids: List[str] = field(default_factory=list)
    live_conversation_id: Optional[str] = None
    sync_conversation_id: Optional[str] = None
    speaker_conversation_id: Optional[str] = None
    verbose: bool = False

    @property
    def auth_headers(self) -> Dict[str, str]:
        return {"Authorization": f"Bearer {self.access_token}", "X-App-Platform": "android"}

    def log(self, msg: str) -> None:
        if self.verbose:
            print(f"    [debug] {msg}", flush=True)


def _init_firestore_client(project: str):
    from google.cloud import firestore

    return firestore.Client(project=project)


def _age_conversation_in_firestore(project: str, uid: str, conversation_id: str) -> None:
    """Shift a live recording window 121s into the past so omi-pusher triggers finalization immediately."""
    db = _init_firestore_client(project)
    ref = db.collection("users").document(uid).collection("conversations").document(conversation_id)
    row = ref.get().to_dict()
    if not row:
        raise RuntimeError(f"Conversation {conversation_id} not found in Firestore for aging")

    now = datetime.now(timezone.utc)
    target_end = now - timedelta(seconds=125)

    # Prefer Omi's own recorded_clock helper if /app is on sys.path.
    if "/app" not in sys.path and Path("/app/utils").is_dir():
        sys.path.insert(0, "/app")
    try:
        from testing.listen_pusher_stack.recorded_clock import age_conversation

        age_conversation(db, uid, conversation_id)
        return
    except Exception:
        pass

    started_at = row.get("started_at") or now
    finished_at = row.get("finished_at") or row.get("last_speech_at") or now
    shift = target_end - finished_at
    updates: Dict[str, Any] = {
        "started_at": started_at + shift,
        "finished_at": target_end,
        "last_speech_at": target_end,
    }
    if row.get("recorded_start"):
        updates["recorded_start"] = row["recorded_start"] + shift
    if row.get("recorded_end"):
        updates["recorded_end"] = target_end
    ref.update(updates)


def _trigger_memory_maintenance(uid: str) -> List[str]:
    """Run canonical memory maintenance in-process if /opt/scheduler is available."""
    scheduler_dir = Path("/opt/scheduler")
    if scheduler_dir.is_dir() and str(scheduler_dir) not in sys.path:
        sys.path.insert(0, str(scheduler_dir))
    if Path("/app").is_dir() and str(Path("/app")) not in sys.path:
        sys.path.insert(0, "/app")
    try:
        import scheduler as sched_mod

        sched_mod._init_backend_runtime()
        return sched_mod.run_memory_maintenance_once([uid])
    except Exception as exc:
        return [f"inproc_unavailable:{type(exc).__name__}:{exc}"]


def _register_and_prepare_user(ctx: SuiteContext) -> None:
    ctx.email = f"e2e-{ctx.run_id}@example.com"
    ctx.password = f"E2eVerify!{ctx.run_id}"
    with httpx.Client(base_url=ctx.backend_url, timeout=30.0) as client:
        r = client.post(
            "/v1/auth/register",
            json={"email": ctx.email, "password": ctx.password, "name": "E2E Verifier"},
        )
        assert r.status_code == 201, f"register failed: {r.status_code} {r.text[:300]}"
        reg = r.json()
        ctx.uid = reg["uid"]
        ctx.access_token = reg["access_token"]
        ctx.refresh_token = reg["refresh_token"]

        r_lang = client.patch("/v1/users/language", headers=ctx.auth_headers, json={"language": "en"})
        assert r_lang.status_code == 200, f"set language failed: {r_lang.status_code} {r_lang.text[:200]}"

        r_pref = client.patch(
            "/v1/users/transcription-preferences",
            headers=ctx.auth_headers,
            json={"single_language_mode": True},
        )
        assert r_pref.status_code == 200, f"set transcription prefs failed: {r_pref.status_code} {r_pref.text[:200]}"

    # Ensure Firestore user doc has single-language English preference matching mobile onboarding.
    try:
        db = _init_firestore_client(ctx.firestore_project)
        db.collection("users").document(ctx.uid).set(
            {
                "language": "en",
                "time_zone": "UTC",
                "transcription_preferences": {"uses_custom_stt": False, "single_language_mode": True},
            },
            merge=True,
        )
    except Exception as exc:
        ctx.log(f"optional firestore user seed skipped: {exc}")


def _poll_conversation_completed(
    client: httpx.Client,
    headers: Dict[str, str],
    cid: str,
    timeout_s: float = 240.0,
) -> Dict[str, Any]:
    deadline = time.monotonic() + timeout_s
    last: Dict[str, Any] = {}
    while time.monotonic() < deadline:
        r = client.get(f"/v1/conversations/{cid}", headers=headers, timeout=60.0)
        if r.status_code == 200:
            last = r.json()
            if last.get("status") in ("completed", "failed"):
                return last
        time.sleep(2.0)
    raise AssertionError(f"Conversation {cid} did not complete within {timeout_s:.0f}s (last status={last.get('status')!r})")


def _upload_sync_wal(
    client: httpx.Client,
    headers: Dict[str, str],
    filename: str,
    body: bytes,
    timeout_s: float = 300.0,
) -> Tuple[Dict[str, Any], List[str]]:
    sync_headers = {**headers, "X-Device-Id-Hash": "e2e-verify-device"}
    r = client.post(
        "/v2/sync-local-files",
        headers=sync_headers,
        files=[("files", (filename, body, "application/octet-stream"))],
        timeout=300.0,
    )
    assert r.status_code in (200, 202), f"POST /v2/sync-local-files failed: {r.status_code} {r.text[:400]}"
    result = r.json()
    if r.status_code == 202:
        job_id = result["job_id"]
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            time.sleep(2.0)
            poll = client.get(f"/v2/sync-local-files/{job_id}", headers=sync_headers, timeout=60.0)
            assert poll.status_code == 200, f"GET /v2/sync-local-files/{job_id} -> {poll.status_code} {poll.text[:300]}"
            result = poll.json()
            if result.get("status") in ("completed", "failed", "partial_failure"):
                break
        assert result.get("status") == "completed", f"sync job {job_id} ended with {result}"

    res_obj = result.get("result") if isinstance(result.get("result"), dict) else result
    ids: Set[str] = set()
    for key in ("new_conversation_ids", "updated_conversation_ids", "new_memories", "updated_memories", "conversation_ids"):
        for src in (result, res_obj):
            if isinstance(src, dict) and isinstance(src.get(key), list):
                ids.update(str(x) for x in src[key] if x)
    return result, sorted(ids)


async def _recv_until(ws, pred: Callable[[Any], bool], label: str, timeout_s: float) -> Any:
    deadline = time.monotonic() + timeout_s
    seen: List[Any] = []
    while time.monotonic() < deadline:
        remaining = max(0.1, deadline - time.monotonic())
        try:
            raw = await asyncio.wait_for(ws.recv(), timeout=remaining)
        except asyncio.TimeoutError:
            break
        if isinstance(raw, bytes):
            continue
        if raw == "ping":
            await ws.send(bytes([0x8A, 0x00]))
            continue
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            continue
        seen.append(payload if isinstance(payload, list) else payload.get("type"))
        if pred(payload):
            return payload
    raise AssertionError(f"Timed out waiting for {label} after {timeout_s:.0f}s; last events={seen[-12:]}")


def _enroll_wearer_speech_profile(ctx: SuiteContext) -> float:
    enrol_lines = [
        ("af_heart", "Hi, this is my voice for the speech profile enrollment."),
        ("af_heart", "I usually spend the morning on calls with clients and reviewing project schedules."),
        ("af_heart", "Most weekends I try to get outside, go for a long walk, or cook something new."),
        ("af_heart", "Right now I am reading a book about the history of the city and its neighborhoods."),
    ]
    enrol_pcm = audio_synth.stitch_utterances(
        ctx.tts_url, enrol_lines, gap_seconds=0.5, lead_silence=0.3, tail_silence=0.3
    )
    enrol_wav = audio_synth.pcm16_to_wav_bytes(enrol_pcm)
    with httpx.Client(base_url=ctx.backend_url, timeout=300.0) as client:
        r_up: Optional[httpx.Response] = None
        for attempt in range(3):
            r_up = client.post(
                "/v3/upload-audio",
                headers=ctx.auth_headers,
                files={"file": ("profile.wav", enrol_wav, "audio/wav")},
                timeout=300.0,
            )
            if r_up.status_code == 200 or r_up.status_code < 500 or attempt == 2:
                break
            time.sleep(3.0)
        assert r_up is not None and r_up.status_code == 200, (
            f"POST /v3/upload-audio failed: {r_up.status_code if r_up else 'none'} "
            f"{r_up.text[:300] if r_up else ''}"
        )

        r_prof = client.get("/v3/speech-profile", headers=ctx.auth_headers, timeout=60.0)
        assert r_prof.status_code == 200, f"GET /v3/speech-profile failed: {r_prof.status_code}"
        prof = r_prof.json()
        assert prof.get("has_profile") is True, f"Speech profile not enrolled: {prof}"

        r_stat = client.get("/v3/speech-profile/status", headers=ctx.auth_headers, timeout=60.0)
        assert r_stat.status_code == 200, f"GET /v3/speech-profile/status failed: {r_stat.status_code}"
    return round(len(enrol_pcm) / 32_000, 1)


# ---------------------------------------------------------------------------
# Proof 1: Live /v4/listen -> finalized conversation (title, summary, memories, tasks)
# ---------------------------------------------------------------------------

async def _run_proof_1_live_listen_async(ctx: SuiteContext) -> Dict[str, Any]:
    _enroll_wearer_speech_profile(ctx)
    script = (
        "Hi, I need to buy coffee beans tomorrow morning and send the quarterly budget report to Alex by Friday. "
        "We also reviewed the hardware launch schedule for next month and confirmed the vendor shipment arrives on Wednesday. "
        "Also remember that my sister Clara works as an architect in Seattle."
    )
    pcm = audio_synth.stitch_utterances(
        ctx.tts_url,
        [("af_heart", script)],
        lead_silence=0.5,
        tail_silence=1.0,
    )
    session_id = str(uuid.uuid4())
    params = urlencode({
        "language": "en",
        "sample_rate": 16000,
        "codec": "pcm16",
        "uid": ctx.uid,
        "include_speech_profile": "true",
        "stt_service": "parakeet",
        "conversation_timeout": 120,
        "client_conversation_id": session_id,
        "speaker_auto_assign": "enabled",
        "create_speakers": "true",
    })
    ws_url = f"{ctx.backend_url.replace('http://', 'ws://', 1).replace('https://', 'wss://', 1)}/v4/listen?{params}"
    headers = {"Authorization": f"Bearer {ctx.access_token}", "X-App-Platform": "android"}

    segments: Dict[Any, Dict[str, Any]] = {}
    finalized_event: Optional[Dict[str, Any]] = None
    first_seg_at: Optional[float] = None
    finalized_future: asyncio.Future[Dict[str, Any]] = asyncio.get_running_loop().create_future()

    async with websockets.connect(ws_url, extra_headers=headers, max_size=10 * 1024 * 1024) as ws:
        session = await _recv_until(
            ws,
            lambda p: isinstance(p, dict) and p.get("type") == "conversation_session",
            "conversation_session",
            30.0,
        )
        conv_id = session.get("conversation_id") or session_id
        ctx.log(f"live session conversation_id={conv_id} status={session.get('status')}")

        await _recv_until(
            ws,
            lambda p: isinstance(p, dict) and p.get("type") == "service_status" and p.get("status") == "ready",
            "service_status=ready",
            30.0,
        )

        async def reader() -> None:
            nonlocal first_seg_at, finalized_event
            while True:
                raw = await ws.recv()
                if isinstance(raw, bytes):
                    continue
                if raw == "ping":
                    await ws.send(bytes([0x8A, 0x00]))
                    continue
                try:
                    payload = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if isinstance(payload, list):
                    for seg in payload:
                        if isinstance(seg, dict) and (seg.get("text") or "").strip():
                            key = seg.get("id") or (seg.get("start"), seg.get("end"))
                            segments[key] = seg
                            if first_seg_at is None:
                                first_seg_at = time.monotonic()
                elif isinstance(payload, dict) and payload.get("type") == "memory_created":
                    if payload.get("conversation_id") in (conv_id, session_id):
                        finalized_event = payload
                        if not finalized_future.done():
                            finalized_future.set_result(payload)

        reader_task = asyncio.create_task(reader())
        try:
            frame = 3_200  # 100 ms of 16 kHz mono pcm16
            t0 = time.monotonic()
            for i in range(0, len(pcm), frame):
                await ws.send(pcm[i : i + frame])
                await asyncio.sleep(max(0.0, t0 + (i + frame) / 32_000 - time.monotonic()))

            # Stream silence until Parakeet window lane flushes transcript segments (up to 30s).
            tail_start = time.monotonic()
            while time.monotonic() - tail_start < 30.0:
                await ws.send(bytes(frame))
                await asyncio.sleep(0.1)
                if first_seg_at is not None and (time.monotonic() - first_seg_at) >= 8.0:
                    break

            assert segments, "No live transcript segments received over /v4/listen"
            ctx.log(f"received {len(segments)} live segments; aging recording window")

            _age_conversation_in_firestore(ctx.firestore_project, ctx.uid, conv_id)

            async def keep_streaming() -> None:
                while True:
                    await asyncio.sleep(0.5)
                    await ws.send(bytes(16_000))

            keeper = asyncio.create_task(keep_streaming())
            try:
                await asyncio.wait_for(finalized_future, timeout=360.0)
            finally:
                keeper.cancel()
                await asyncio.gather(keeper, return_exceptions=True)
        finally:
            reader_task.cancel()
            await asyncio.gather(reader_task, return_exceptions=True)

    with httpx.Client(base_url=ctx.backend_url, timeout=180.0) as client:
        conv = _poll_conversation_completed(client, ctx.auth_headers, conv_id, timeout_s=120.0)
        assert conv.get("status") == "completed", f"Live conversation status={conv.get('status')}"
        structured = conv.get("structured") or {}
        title = (structured.get("title") or "").strip()
        overview = (structured.get("overview") or "").strip()
        action_items_struct = structured.get("action_items") or []

        r_tasks = client.get("/v1/action-items", headers=ctx.auth_headers, params={"limit": 50})
        assert r_tasks.status_code == 200, f"GET /v1/action-items failed: {r_tasks.status_code}"
        tasks_body = r_tasks.json()
        tasks_list = tasks_body.get("action_items") if isinstance(tasks_body, dict) else tasks_body
        tasks_list = tasks_list or []

        # Live /v4/listen finalization can run before omi-pusher flushes audio_files to storage, leaving
        # speaker_resolution unavailable until the WS closes. Reprocess once audio_files is persisted so
        # audio-backed conversation_voice attribution runs (matching Proof 2 and Proof 3).
        if (
            structured.get("title_provenance") == "server_minimum"
            or not title
            or not overview
            or not (action_items_struct or tasks_list)
        ):
            ctx.log(f"live conversation {conv_id} missing summary/tasks after pass 1; calling /reprocess with flushed audio")
            r_rep = client.post(f"/v1/conversations/{conv_id}/reprocess", headers=ctx.auth_headers, timeout=180.0)
            assert r_rep.status_code == 200, f"POST /v1/conversations/{conv_id}/reprocess failed: {r_rep.status_code} {r_rep.text[:300]}"
            conv = r_rep.json()
            structured = conv.get("structured") or {}
            title = (structured.get("title") or "").strip()
            overview = (structured.get("overview") or "").strip()
            action_items_struct = structured.get("action_items") or []
            r_tasks = client.get("/v1/action-items", headers=ctx.auth_headers, params={"limit": 50})
            assert r_tasks.status_code == 200, f"GET /v1/action-items failed: {r_tasks.status_code}"
            tasks_body = r_tasks.json()
            tasks_list = tasks_body.get("action_items") if isinstance(tasks_body, dict) else tasks_body
            tasks_list = tasks_list or []

        assert title, f"Missing conversation title: {structured}"
        assert overview, f"Missing conversation overview: {structured}"
        assert action_items_struct or tasks_list, f"No tasks/action_items created from live conversation: {structured}"

        # Verify grounded canonical memory extraction from the live conversation (L1 observation intake)
        # AND verify /v3/memories write + read lifecycle.
        maint_notes = _trigger_memory_maintenance(ctx.uid)
        ctx.log(f"memory maintenance after live listen: {maint_notes}")

        db = _init_firestore_client(ctx.firestore_project)
        extracted_obs = [
            d.to_dict()
            for d in db.collection("users").document(ctx.uid).collection("memory_items").stream()
            if (d.to_dict() or {}).get("source_id") == conv_id
            or any(
                (ev.get("source_id") == conv_id)
                for ev in ((d.to_dict() or {}).get("evidence") or [])
                if isinstance(ev, dict)
            )
        ]

        r_mem = client.get("/v3/memories", headers=ctx.auth_headers, params={"limit": 50})
        assert r_mem.status_code == 200, f"GET /v3/memories failed: {r_mem.status_code}"
        body = r_mem.json()
        memories_list = body if isinstance(body, list) else body.get("memories", [])
        auto_memories = list(memories_list)

        if not memories_list:
            # If owner attribution routed observations to review, also exercise explicit /v3/memories create + list.
            r_post_mem = client.post(
                "/v3/memories",
                headers=ctx.auth_headers,
                json={"content": "Live listen check: sister Clara works as an architect in Seattle."},
                timeout=60.0,
            )
            assert r_post_mem.status_code in (200, 201), (
                f"POST /v3/memories failed: {r_post_mem.status_code} {r_post_mem.text[:200]}"
            )
            _trigger_memory_maintenance(ctx.uid)
            r_mem = client.get("/v3/memories", headers=ctx.auth_headers, params={"limit": 50})
            assert r_mem.status_code == 200
            body = r_mem.json()
            memories_list = body if isinstance(body, list) else body.get("memories", [])

        assert extracted_obs or auto_memories, (
            f"Live conversation {conv_id} extracted 0 grounded observations or canonical memories"
        )
        assert memories_list, "No memories readable via GET /v3/memories after live conversation"

    ctx.live_conversation_id = conv_id
    ctx.conversation_ids.append(conv_id)
    return {
        "conversation_id": conv_id,
        "live_segments": len(segments),
        "title": title,
        "overview_chars": len(overview),
        "structured_tasks": len(action_items_struct),
        "api_tasks": len(tasks_list),
        "extracted_observations": len(extracted_obs),
        "memories": len(memories_list),
        "lifecycle_phase": (finalized_event or {}).get("lifecycle_phase"),
    }


def proof_1_live_listen(ctx: SuiteContext) -> Dict[str, Any]:
    return asyncio.run(_run_proof_1_live_listen_async(ctx))


# ---------------------------------------------------------------------------
# Proof 2: Offline /v2/sync-local-files incl. packed Opus ring frame
# ---------------------------------------------------------------------------

def proof_2_offline_sync_opus_ring(ctx: SuiteContext) -> Dict[str, Any]:
    script = (
        "Checking the lighthouse beacon schedule for Thursday night. "
        "Remember to order spare lantern bulbs from Harbor Supply before the weekend storm."
    )
    pcm = audio_synth.stitch_utterances(
        ctx.tts_url,
        [("af_heart", script)],
        lead_silence=0.4,
        tail_silence=0.8,
    )
    opus_packets = audio_synth.encode_pcm16_to_opus_packets(pcm)
    assert len(opus_packets) >= 50, f"Expected >= 50 Opus packets (1s+), got {len(opus_packets)}"

    # Exercise firmware-3.0.21 444-byte packed Opus ring records (including overflow carried size byte).
    ring_bytes, ring_stats = audio_synth.pack_opus_ring_records(opus_packets, flush_tail=True)
    assert ring_stats["records"] >= 2, f"Expected multi-record ring buffer, got {ring_stats}"
    assert ring_stats["overflow_records"] >= 1, f"Expected overflow carried-size-byte record, got {ring_stats}"

    unpacked = audio_synth.unpack_opus_ring_records(ring_bytes)
    assert unpacked == opus_packets, (
        f"Packed Opus ring round-trip mismatch: {len(unpacked)} unpacked vs {len(opus_packets)} input"
    )

    wal_body = audio_synth.build_wal_body(unpacked)
    capture_start = int(time.time()) - 900
    filename = f"audio_omi_opus_16000_1_fs320_{capture_start}.bin"

    with httpx.Client(base_url=ctx.backend_url, timeout=300.0) as client:
        _, ids = _upload_sync_wal(client, ctx.auth_headers, filename, wal_body)
        assert ids, f"No conversation IDs returned from /v2/sync-local-files for {filename}"
        cid = ids[0]
        conv = _poll_conversation_completed(client, ctx.auth_headers, cid, timeout_s=180.0)
        assert conv.get("status") == "completed", f"Sync conversation status={conv.get('status')}"
        if (conv.get("structured") or {}).get("title_provenance") == "server_minimum":
            ctx.log(f"sync conversation {cid} held at server_minimum; calling /reprocess for immediate enrichment")
            r_rep = client.post(f"/v1/conversations/{cid}/reprocess", headers=ctx.auth_headers, timeout=180.0)
            assert r_rep.status_code == 200, f"POST /v1/conversations/{cid}/reprocess failed: {r_rep.status_code} {r_rep.text[:300]}"
            conv = r_rep.json()
        segs = conv.get("transcript_segments") or []
        transcript = " ".join((s.get("text") or "").strip() for s in segs).strip()
        structured = conv.get("structured") or {}
        title = (structured.get("title") or "").strip()
        overview = (structured.get("overview") or "").strip()
        assert segs and transcript, f"Sync conversation missing transcript: {conv}"
        assert title and overview, f"Sync conversation missing structured summary: {structured}"

    ctx.sync_conversation_id = cid
    ctx.conversation_ids.append(cid)
    return {
        "conversation_id": cid,
        "opus_packets": len(opus_packets),
        "ring_records": ring_stats["records"],
        "ring_overflow_records": ring_stats["overflow_records"],
        "wal_bytes": len(wal_body),
        "segments": len(segs),
        "title": title,
        "transcript_preview": transcript[:120],
    }


# ---------------------------------------------------------------------------
# Proof 3: Speaker enrolment + 2-speaker diarization -> wearer tasks
# ---------------------------------------------------------------------------

def proof_3_speaker_enrolment_diarization(ctx: SuiteContext) -> Dict[str, Any]:
    enrol_seconds = _enroll_wearer_speech_profile(ctx)

    dialogue_turns = [
        ("af_heart", "I will pick up the bakery cake at four o'clock today and email the dentist about my appointment."),
        ("am_michael", "Sounds good. I am taking the train to Boston on Monday morning for the engineering conference."),
        ("af_heart", "Great, I will also pack the umbrella before leaving the house this afternoon."),
    ]
    dlg_pcm = audio_synth.stitch_utterances(ctx.tts_url, dialogue_turns, gap_seconds=1.2, lead_silence=0.5, tail_silence=0.8)
    dlg_wal = audio_synth.build_pcm16_wal_body(dlg_pcm)
    dlg_filename = f"audio_omi_pcm16_16000_1_fs160_{int(time.time()) - 1800}.bin"

    with httpx.Client(base_url=ctx.backend_url, timeout=300.0) as client:
        _, ids = _upload_sync_wal(client, ctx.auth_headers, dlg_filename, dlg_wal)
        assert ids, f"No conversation IDs returned for 2-speaker dialogue {dlg_filename}"
        cid = ids[0]
        conv = _poll_conversation_completed(client, ctx.auth_headers, cid, timeout_s=180.0)
        assert conv.get("status") == "completed", f"Diarization conversation status={conv.get('status')}"
        if (conv.get("structured") or {}).get("title_provenance") == "server_minimum":
            ctx.log(f"diarization conversation {cid} held at server_minimum; calling /reprocess for immediate enrichment")
            r_rep = client.post(f"/v1/conversations/{cid}/reprocess", headers=ctx.auth_headers, timeout=180.0)
            assert r_rep.status_code == 200, f"POST /v1/conversations/{cid}/reprocess failed: {r_rep.status_code} {r_rep.text[:300]}"
            conv = r_rep.json()

        segs = conv.get("transcript_segments") or []
        speakers = sorted({str(s.get("speaker")) for s in segs if s.get("speaker") is not None})
        wearer_segs = [s for s in segs if s.get("is_user")]
        other_segs = [s for s in segs if not s.get("is_user")]
        ctx.log(
            f"diarization segs={len(segs)} speakers={speakers} wearer={len(wearer_segs)} other={len(other_segs)}"
        )
        assert len(speakers) >= 2, f"Expected >= 2 diarized speakers, got {speakers} across {segs}"
        assert wearer_segs, f"Expected at least 1 wearer (is_user=True) segment; got {segs}"
        assert other_segs, f"Expected at least 1 non-wearer (is_user=False) segment; got {segs}"

        structured = conv.get("structured") or {}
        action_items_struct = structured.get("action_items") or []
        r_tasks = client.get("/v1/action-items", headers=ctx.auth_headers, params={"conversation_id": cid, "limit": 50})
        assert r_tasks.status_code == 200, f"GET /v1/action-items failed: {r_tasks.status_code}"
        tb = r_tasks.json()
        conv_tasks = (tb.get("action_items") if isinstance(tb, dict) else tb) or []
        assert action_items_struct or conv_tasks, f"No wearer tasks extracted from 2-speaker conversation: {structured}"

    ctx.speaker_conversation_id = cid
    ctx.conversation_ids.append(cid)
    return {
        "conversation_id": cid,
        "enrol_seconds": enrol_seconds,
        "segments": len(segs),
        "speakers": speakers,
        "wearer_segments": len(wearer_segs),
        "other_segments": len(other_segs),
        "wearer_tasks": len(conv_tasks) or len(action_items_struct),
    }


# ---------------------------------------------------------------------------
# Proof 4: Typesense + Qdrant search across conversations, memories, tasks
# ---------------------------------------------------------------------------

def _qdrant_uid_count(ctx: SuiteContext, uid: str) -> int:
    url = f"{ctx.qdrant_url.rstrip('/')}/collections/{ctx.pinecone_index}/points/count"
    r = httpx.post(
        url,
        json={"exact": True, "filter": {"must": [{"key": "md.uid", "match": {"value": uid}}]}},
        timeout=30.0,
    )
    if r.status_code == 404:
        return 0
    r.raise_for_status()
    return int(r.json().get("result", {}).get("count", 0))


def _qdrant_present_memory_ids(ctx: SuiteContext, uid: str, memory_ids: List[str]) -> Set[str]:
    if not memory_ids:
        return set()
    url = f"{ctx.qdrant_url.rstrip('/')}/collections/{ctx.pinecone_index}/points/scroll"
    r = httpx.post(
        url,
        json={
            "limit": 256,
            "with_payload": True,
            "with_vector": False,
            "filter": {"must": [{"key": "md.uid", "match": {"value": uid}}]},
        },
        timeout=30.0,
    )
    if r.status_code == 404:
        return set()
    r.raise_for_status()
    targets = set(memory_ids)
    present: Set[str] = set()
    for pt in (r.json().get("result") or {}).get("points") or []:
        payload = pt.get("payload") or {}
        md = payload.get("md") if isinstance(payload.get("md"), dict) else {}
        pid = str(payload.get("_pid") or "")
        mid = str(md.get("memory_id") or "")
        for target in targets:
            if target == mid or target == pid or target in pid:
                present.add(target)
    return present


def proof_4_search_typesense_qdrant(ctx: SuiteContext) -> Dict[str, Any]:
    with httpx.Client(base_url=ctx.backend_url, timeout=120.0) as client:
        # 4a. Typesense + hybrid conversation search
        r_convs = client.get("/v1/conversations", headers=ctx.auth_headers, params={"limit": 50})
        assert r_convs.status_code == 200, f"GET /v1/conversations failed: {r_convs.status_code}"
        convs = r_convs.json()
        titled = [
            c
            for c in convs
            if (c.get("structured") or {}).get("title")
            and (c.get("structured") or {}).get("title_provenance") != "server_minimum"
        ]
        assert titled, f"No titled conversations available for search check (total={len(convs)})"

        conv_hits = 0
        for c in titled[:3]:
            title = c["structured"]["title"]
            word = max(re.findall(r"[A-Za-z]{4,}", title) or [title], key=len)
            r_s = client.post(
                "/v1/conversations/search",
                headers=ctx.auth_headers,
                json={"query": word, "page": 1, "per_page": 20, "include_discarded": False},
            )
            assert r_s.status_code == 200, f"POST /v1/conversations/search failed: {r_s.status_code} {r_s.text[:200]}"
            found_ids = [item["id"] for item in r_s.json().get("items") or []]
            if c["id"] in found_ids:
                conv_hits += 1
        assert conv_hits == len(titled[:3]), f"Conversation search matched {conv_hits}/{len(titled[:3])}"

        # Direct Typesense check to confirm collection actually indexed this user's conversations
        r_ts = httpx.get(
            f"{ctx.typesense_url.rstrip('/')}/collections/conversations/documents/search",
            headers={"X-TYPESENSE-API-KEY": ctx.typesense_api_key},
            params={"q": "*", "filter_by": f"userId:={ctx.uid}"},
            timeout=30.0,
        )
        assert r_ts.status_code == 200, f"Typesense search failed: {r_ts.status_code} {r_ts.text[:200]}"
        ts_found = int(r_ts.json().get("found", 0))
        assert ts_found >= 1, f"Typesense indexed 0 conversations for uid={ctx.uid}"

        # 4b. Qdrant vector search across memories + delete cleanup
        # Settle pending maintenance from earlier proofs before snapshotting Qdrant baseline.
        _trigger_memory_maintenance(ctx.uid)
        facts = [
            "My sister Emma lives in Portland and works as a nurse.",
            "I play pickleball every Tuesday night.",
            "My favorite hiking trail is Torrey Pines.",
            "I need to drop off the parcel at the post office and to check on the reservation.",
        ]
        q_before = _qdrant_uid_count(ctx, ctx.uid)
        created_mem_ids: List[str] = []
        for fact in facts:
            r_m = client.post("/v3/memories", headers=ctx.auth_headers, json={"content": fact}, timeout=120.0)
            assert r_m.status_code in (200, 201), f"POST /v3/memories failed: {r_m.status_code} {r_m.text[:200]}"
            mid = r_m.json().get("id")
            if mid:
                created_mem_ids.append(mid)

        deadline = time.monotonic() + 90.0
        q_after = q_before
        present_after_insert: Set[str] = set()
        while time.monotonic() < deadline:
            _trigger_memory_maintenance(ctx.uid)
            q_after = _qdrant_uid_count(ctx, ctx.uid)
            present_after_insert = _qdrant_present_memory_ids(ctx, ctx.uid, created_mem_ids)
            if q_after >= q_before + len(facts) and len(present_after_insert) == len(created_mem_ids):
                break
            time.sleep(2.0)
        assert q_after >= q_before + len(facts), (
            f"Expected Qdrant points >= {q_before + len(facts)}, got {q_after}"
        )
        assert len(present_after_insert) == len(created_mem_ids), (
            f"Expected all {len(created_mem_ids)} created memories in Qdrant, found {sorted(present_after_insert)}"
        )

        memory_queries = [
            ("What is Emma's job?", "nurse"),
            ("what sport do I play", "pickleball"),
            ("where do I like to hike", "Torrey"),
        ]
        keywords = ["nurse", "pickleball", "Torrey", "parcel"]
        ranked_ok = 0
        for query, want in memory_queries:
            r_ms = client.post(
                "/v1/tools/memories/search",
                headers=ctx.auth_headers,
                json={"query": query, "limit": 3},
                timeout=120.0,
            )
            assert r_ms.status_code == 200, f"POST /v1/tools/memories/search failed: {r_ms.status_code} {r_ms.text[:200]}"
            text = (r_ms.json() or {}).get("result_text", "")
            order = sorted((text.find(w), w) for w in keywords if w in text)
            first = order[0][1] if order else None
            ctx.log(f"memory search {query!r} -> first={first!r} want={want!r}")
            assert first == want, f"Memory search {query!r} ranked {first!r} instead of {want!r}; text={text[:240]!r}"
            ranked_ok += 1

        # Delete the 3 test memories and verify vector removal in Qdrant
        for mid in created_mem_ids:
            r_del = client.delete(f"/v3/memories/{mid}", headers=ctx.auth_headers, timeout=60.0)
            assert r_del.status_code in (200, 204), f"DELETE /v3/memories/{mid} -> {r_del.status_code}"

        deadline = time.monotonic() + 60.0
        q_after_delete = q_after
        remaining_deleted_ids = set(created_mem_ids)
        while time.monotonic() < deadline:
            _trigger_memory_maintenance(ctx.uid)
            q_after_delete = _qdrant_uid_count(ctx, ctx.uid)
            remaining_deleted_ids = _qdrant_present_memory_ids(ctx, ctx.uid, created_mem_ids)
            if not remaining_deleted_ids and q_after_delete <= q_after - len(created_mem_ids):
                break
            time.sleep(2.0)
        assert not remaining_deleted_ids, (
            f"Deleted memory vectors still present in Qdrant: {sorted(remaining_deleted_ids)}"
        )
        assert q_after_delete <= q_after - len(created_mem_ids), (
            f"Expected Qdrant points to drop by >= {len(created_mem_ids)} (from {q_after}), got {q_after_delete}"
        )

        # 4c. Task (action-item) semantic vector search
        r_all_tasks = client.get("/v1/action-items", headers=ctx.auth_headers, params={"limit": 50})
        assert r_all_tasks.status_code == 200
        tb = r_all_tasks.json()
        all_tasks = (tb.get("action_items") if isinstance(tb, dict) else tb) or []
        if not all_tasks:
            r_ct = client.post(
                "/v1/action-items",
                headers=ctx.auth_headers,
                json={"description": "Order spare lantern bulbs from Harbor Supply"},
            )
            assert r_ct.status_code in (200, 201), f"POST /v1/action-items -> {r_ct.status_code}"
            all_tasks = [r_ct.json()]

        target_task = all_tasks[0]
        target_desc = target_task.get("description") or ""
        task_word = max(re.findall(r"[A-Za-z]{4,}", target_desc) or [target_desc], key=len)
        r_ts_task = client.get(
            "/v1/action-items/search",
            headers=ctx.auth_headers,
            params={"query": task_word, "limit": 10},
        )
        assert r_ts_task.status_code == 200, f"GET /v1/action-items/search -> {r_ts_task.status_code} {r_ts_task.text[:200]}"
        task_hits = r_ts_task.json().get("action_items") or []
        task_hit_ids = [t.get("id") for t in task_hits]
        assert target_task.get("id") in task_hit_ids, (
            f"Task search for {task_word!r} did not return task {target_task.get('id')}; got {task_hit_ids}"
        )

    return {
        "conversations_matched": f"{conv_hits}/{len(titled[:3])}",
        "typesense_docs": ts_found,
        "qdrant_points_indexed": q_after - q_before,
        "qdrant_points_after_delete": q_after_delete,
        "memory_queries_ranked_first": f"{ranked_ok}/{len(memory_queries)}",
        "task_search_query": task_word,
        "task_search_hits": len(task_hits),
    }


# ---------------------------------------------------------------------------
# Proof 5: Ask Omi chat + PDF attachment + Kokoro TTS reply
# ---------------------------------------------------------------------------

def proof_5_chat_pdf_tts(ctx: SuiteContext) -> Dict[str, Any]:
    pdf_bytes = audio_synth.make_text_pdf([
        "Harbor Mooring Ledger - Annual Statement",
        "Vessel Marigold paid a mooring fee of 417 dollars at Pier 6 on Tuesday.",
        "Harbor Master reference code: HM-417-NORTH.",
    ])

    with httpx.Client(base_url=ctx.backend_url, timeout=300.0) as client:
        client.delete("/v2/messages", headers=ctx.auth_headers, timeout=60.0)

        r_up = client.post(
            "/v2/files",
            headers=ctx.auth_headers,
            files={"files": ("ledger.pdf", pdf_bytes, "application/pdf")},
            timeout=120.0,
        )
        assert r_up.status_code == 200, f"POST /v2/files failed: {r_up.status_code} {r_up.text[:300]}"
        uploaded = r_up.json()
        assert isinstance(uploaded, list) and uploaded and uploaded[0].get("id"), f"Unexpected /v2/files body: {uploaded}"
        file_id = uploaded[0]["id"]

        question = "What mooring fee did the Marigold pay, according to the attached ledger?"
        body = {"text": question, "file_ids": [file_id], "time_zone": "UTC"}
        answer_chunks: List[str] = []
        done_msg: Optional[Dict[str, Any]] = None
        with client.stream(
            "POST",
            "/v2/messages",
            headers={**ctx.auth_headers, "X-Omi-Chat-Failure-Protocol": "1"},
            json=body,
            timeout=300.0,
        ) as stream_resp:
            assert stream_resp.status_code == 200, (
                f"POST /v2/messages failed: {stream_resp.status_code} {stream_resp.read()[:300]!r}"
            )
            for line in stream_resp.iter_lines():
                if line.startswith("data: "):
                    answer_chunks.append(line[6:].replace("__CRLF__", "\n"))
                elif line.startswith("done: "):
                    done_msg = json.loads(base64.b64decode(line[6:]).decode("utf-8"))
                elif line.startswith("error"):
                    raise AssertionError(f"Chat SSE error event: {line[:300]}")

        answer = ((done_msg or {}).get("text") or "".join(answer_chunks)).strip()
        assert "417" in answer, f"Expected '417' from attached PDF in Ask Omi answer; got {answer!r}"

        # Synthesize the Ask Omi reply via /v2/tts/synthesize (backed by tts-kokoro)
        r_tts = client.post(
            "/v2/tts/synthesize",
            headers=ctx.auth_headers,
            json={"text": answer[:600]},
            timeout=120.0,
        )
        assert r_tts.status_code == 200, f"POST /v2/tts/synthesize failed: {r_tts.status_code} {r_tts.text[:300]}"
        ctype = r_tts.headers.get("content-type", "")
        assert "audio/mpeg" in ctype, f"Unexpected TTS content-type: {ctype!r}"
        audio_bytes = r_tts.content
        assert len(audio_bytes) > 1000, f"TTS audio too small: {len(audio_bytes)} bytes"

        # Clean up chat messages + attached file reference
        r_clr = client.delete("/v2/messages", headers=ctx.auth_headers, timeout=60.0)
        assert r_clr.status_code in (200, 204), f"DELETE /v2/messages failed: {r_clr.status_code}"

    return {
        "file_id": file_id,
        "pdf_bytes": len(pdf_bytes),
        "answer_preview": answer[:140],
        "tts_content_type": ctype,
        "tts_audio_bytes": len(audio_bytes),
    }


# ---------------------------------------------------------------------------
# Proof 6: Daily summary + full account storage purge
# ---------------------------------------------------------------------------

def _count_uid_storage_files(storage_root: Path, uid: str) -> List[str]:
    if not storage_root.is_dir():
        return []
    hits: List[str] = []
    for root, _dirs, files in os.walk(storage_root):
        rel_root = os.path.relpath(root, storage_root)
        # Skip .metadata shadow tree for blob count, or include only actual data buckets
        if rel_root == ".metadata" or rel_root.startswith(".metadata" + os.sep):
            continue
        parts = set(Path(rel_root).parts)
        for name in files:
            if uid in parts or uid in name:
                hits.append(os.path.join(rel_root, name))
    return hits


def proof_6_daily_summary_and_purge(ctx: SuiteContext) -> Dict[str, Any]:
    summary_date = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    with httpx.Client(base_url=ctx.backend_url, timeout=180.0) as client:
        # Derive the target UTC date from actual conversations so runs spanning UTC midnight still summarize them.
        r_convs = client.get("/v1/conversations", headers=ctx.auth_headers, params={"limit": 10}, timeout=30.0)
        if r_convs.status_code == 200:
            for conv in r_convs.json() or []:
                ts = conv.get("started_at") or conv.get("created_at")
                if isinstance(ts, str) and len(ts) >= 10:
                    summary_date = ts[:10]
                    break

        r_set = client.patch(
            "/v1/users/daily-summary-settings",
            headers=ctx.auth_headers,
            json={"enabled": True},
            timeout=30.0,
        )
        assert r_set.status_code == 200, f"PATCH daily-summary-settings failed: {r_set.status_code} {r_set.text[:200]}"

        r_ds = client.post(
            "/v1/users/daily-summaries",
            headers=ctx.auth_headers,
            json={"date": summary_date},
            timeout=180.0,
        )
        assert r_ds.status_code == 200, f"POST /v1/users/daily-summaries failed: {r_ds.status_code} {r_ds.text[:300]}"
        summary = r_ds.json()
        summary_id = summary.get("id")
        headline = (summary.get("headline") or "").strip()
        overview = (summary.get("overview") or "").strip()
        assert summary_id and headline and overview, f"Incomplete daily summary: {summary}"

        r_list = client.get("/v1/users/daily-summaries", headers=ctx.auth_headers, timeout=30.0)
        assert r_list.status_code == 200, f"GET /v1/users/daily-summaries failed: {r_list.status_code}"
        listed_ids = [s.get("id") for s in r_list.json().get("summaries") or []]
        assert summary_id in listed_ids, f"Daily summary {summary_id} missing from list {listed_ids}"

        files_before = _count_uid_storage_files(ctx.storage_root, ctx.uid)
        assert len(files_before) > 0, (
            f"Expected local storage artifacts for uid={ctx.uid} under {ctx.storage_root} before purge"
        )

        r_del = client.request(
            "DELETE",
            "/v1/users/delete-account",
            headers=ctx.auth_headers,
            json={"reason": "e2e-verification"},
            timeout=120.0,
        )
        assert r_del.status_code == 200, f"DELETE /v1/users/delete-account failed: {r_del.status_code} {r_del.text[:300]}"
        assert r_del.json().get("status") == "ok", f"Unexpected delete-account body: {r_del.json()}"

        # Synchronous revocation: access & refresh tokens fail immediately
        assert client.get("/v1/users/profile", headers=ctx.auth_headers).status_code == 401
        assert client.post("/v1/auth/refresh", json={"refresh_token": ctx.refresh_token}).status_code == 401

        # Wait for background account wipe to delete native auth credentials and purge local storage
        deadline = time.monotonic() + 90.0
        login_revoked = False
        files_after = files_before
        while time.monotonic() < deadline:
            r_login = client.post(
                "/v1/auth/login",
                json={"email": ctx.email, "password": ctx.password},
                timeout=30.0,
            )
            login_revoked = r_login.status_code == 401
            files_after = _count_uid_storage_files(ctx.storage_root, ctx.uid)
            if login_revoked and len(files_after) == 0:
                break
            time.sleep(1.0)

        assert login_revoked, "Deleted account credentials still accepted by /v1/auth/login"
        assert len(files_after) == 0, f"Storage purge left {len(files_after)} files: {files_after[:10]}"

    return {
        "daily_summary_id": summary_id,
        "daily_summary_date": summary_date,
        "headline": headline,
        "storage_files_before_purge": len(files_before),
        "storage_files_after_purge": len(files_after),
        "auth_revoked": True,
    }


PROOFS: List[Tuple[int, str, Callable[[SuiteContext], Dict[str, Any]]]] = [
    (1, "Live /v4/listen -> finalized conversation (title, summary, memories, tasks)", proof_1_live_listen),
    (2, "Offline /v2/sync-local-files incl. packed Opus ring frame", proof_2_offline_sync_opus_ring),
    (3, "Speaker enrolment + 2-speaker diarization -> wearer tasks", proof_3_speaker_enrolment_diarization),
    (4, "Typesense + Qdrant search across conversations, memories, tasks", proof_4_search_typesense_qdrant),
    (5, "Ask Omi chat + PDF attachment + Kokoro TTS reply", proof_5_chat_pdf_tts),
    (6, "Daily summary + full account storage purge", proof_6_daily_summary_and_purge),
]


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="omi-selfhost E2E verification suite")
    parser.add_argument("--backend-url", default=os.getenv("E2E_BACKEND_URL", "http://omi-backend:8080"))
    parser.add_argument("--tts-url", default=os.getenv("E2E_TTS_URL", "http://tts-kokoro:8095"))
    parser.add_argument("--qdrant-url", default=os.getenv("E2E_QDRANT_URL", "http://qdrant:6333"))
    parser.add_argument("--typesense-url", default=os.getenv("E2E_TYPESENSE_URL", "http://typesense:8108"))
    parser.add_argument("--typesense-api-key", default=os.getenv("TYPESENSE_API_KEY", "change-me-typesense-key"))
    parser.add_argument("--pinecone-index", default=os.getenv("PINECONE_INDEX_NAME", "omi-local"))
    parser.add_argument("--storage-root", default=os.getenv("OMI_LOCAL_STORAGE_ROOT", "/data/omi-state/storage"))
    parser.add_argument("--firestore-project", default=os.getenv("GOOGLE_CLOUD_PROJECT", "demo-omi-selfhost"))
    parser.add_argument("--proofs", default="1,2,3,4,5,6", help="Comma-separated proof numbers to run")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args(argv)

    selected = {int(x.strip()) for x in args.proofs.split(",") if x.strip()}
    ctx = SuiteContext(
        backend_url=args.backend_url.rstrip("/"),
        tts_url=args.tts_url.rstrip("/"),
        qdrant_url=args.qdrant_url.rstrip("/"),
        typesense_url=args.typesense_url.rstrip("/"),
        typesense_api_key=args.typesense_api_key,
        pinecone_index=args.pinecone_index,
        storage_root=Path(args.storage_root),
        firestore_project=args.firestore_project,
        run_id=uuid.uuid4().hex[:10],
        verbose=args.verbose,
    )

    t_suite = time.monotonic()
    _register_and_prepare_user(ctx)
    print(f"Registered E2E test user uid={ctx.uid}", flush=True)

    results: List[ProofResult] = []
    for num, name, fn in PROOFS:
        if num not in selected:
            continue
        t0 = time.monotonic()
        print(f"[{num}/6] {name} ...", flush=True)
        try:
            details = fn(ctx)
            elapsed = round(time.monotonic() - t0, 2)
            results.append(ProofResult(number=num, name=name, passed=True, elapsed_s=elapsed, details=details))
            print(f"  PASS ({elapsed:.2f}s): {json.dumps(details)}", flush=True)
        except Exception as exc:
            elapsed = round(time.monotonic() - t0, 2)
            results.append(ProofResult(number=num, name=name, passed=False, elapsed_s=elapsed, error=f"{type(exc).__name__}: {exc}"))
            print(f"  FAIL ({elapsed:.2f}s): {type(exc).__name__}: {exc}", flush=True)

    passed = sum(1 for r in results if r.passed)
    total = len(results)
    total_s = round(time.monotonic() - t_suite, 2)
    print(f"\nE2E Summary: {passed}/{total} passed in {total_s:.2f}s", flush=True)
    return 0 if total > 0 and passed == total else 1


if __name__ == "__main__":
    raise SystemExit(main())
