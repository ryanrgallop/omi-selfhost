from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import signal
import sys
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

logging.basicConfig(
    level=os.getenv("SCHEDULER_LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger("omi_selfhost.scheduler")

DEFAULT_UID = 10001
DEFAULT_GID = 10001
DEFAULT_PORT = 8099

ENRICHMENT_MIN_BACKOFF_S = 10.0
ENRICHMENT_MAX_BACKOFF_S = 300.0
ENRICHMENT_SCAN_ROWS = 100

_enrichment_backoff: dict[str, tuple[float, float]] = {}
_v3_wakes_lock = threading.Lock()


def _init_storage_and_drop_privileges() -> None:
    state_root = os.getenv("OMI_HARNESS_STATE_ROOT", "").strip()
    storage_root = os.getenv("OMI_LOCAL_STORAGE_ROOT", "").strip()
    uid = int(os.getenv("OMI_SCHEDULER_UID", str(DEFAULT_UID)))
    gid = int(os.getenv("OMI_SCHEDULER_GID", str(DEFAULT_GID)))

    if os.geteuid() != 0:
        for path in (state_root, storage_root):
            if path:
                Path(path).mkdir(parents=True, exist_ok=True)
        return

    for path in (state_root, storage_root):
        if not path:
            continue
        p = Path(path)
        p.mkdir(parents=True, exist_ok=True)
        os.chown(p, uid, gid)
        for root, dirs, files in os.walk(p):
            os.chown(root, uid, gid)
            for name in dirs:
                os.chown(os.path.join(root, name), uid, gid)
            for name in files:
                os.chown(os.path.join(root, name), uid, gid)

    if hasattr(os, "setgroups"):
        os.setgroups([])
    os.setgid(gid)
    os.setuid(uid)


def _init_backend_runtime() -> None:
    app_dir = Path(os.getenv("OMI_BACKEND_DIR", "/app"))
    if app_dir.is_dir():
        if str(app_dir) not in sys.path:
            sys.path.insert(0, str(app_dir))
        os.chdir(app_dir)

    scheduler_dir = Path(__file__).resolve().parent
    if str(scheduler_dir) not in sys.path:
        sys.path.insert(0, str(scheduler_dir))

    import firebase_admin
    from utils import selfhost_auth

    if not firebase_admin._apps:
        project_id = (
            os.getenv("FIREBASE_AUTH_PROJECT_ID")
            or os.getenv("FIREBASE_PROJECT_ID")
            or os.getenv("GOOGLE_CLOUD_PROJECT")
            or "demo-omi-selfhost"
        )
        if selfhost_auth.is_enabled():
            firebase_admin.initialize_app(
                selfhost_auth.make_anonymous_firebase_credential(),
                options={"projectId": project_id},
            )
            selfhost_auth.install_firebase_auth_bridge()
        else:
            firebase_admin.initialize_app(options={"projectId": project_id})


    import daily_summary_defaults

    defaults = daily_summary_defaults.load_from_env()
    daily_summary_defaults.save_shared_defaults(defaults)
    daily_summary_defaults.install_backend_defaults(defaults)
    logger.info(
        "event=daily_summary_defaults hour=%d time_zone=%s",
        defaults.hour,
        defaults.time_zone,
    )


def _list_user_ids() -> list[str]:
    from database._client import get_firestore_client

    db = get_firestore_client()
    return [snap.id for snap in db.collection("users").select([]).stream()]


def run_memory_maintenance_once(uids: list[str] | None = None) -> list[str]:
    from utils.memory.memory_system import CanonicalApplyStateUnavailable
    from utils.memory.short_term_promotion import run_canonical_short_term_maintenance

    notes: list[str] = []
    run_id = "selfhost-" + datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
    for uid in uids or _list_user_ids():
        try:
            report = run_canonical_short_term_maintenance(uid, run_id=run_id)
        except CanonicalApplyStateUnavailable:
            continue
        except Exception as exc:
            logger.exception("event=memory_maintenance uid=%s error=%s", uid, type(exc).__name__)
            notes.append(f"{uid}:error")
            continue
        outbox = report.outbox if isinstance(report.outbox, dict) else {}
        promoted = len(getattr(report.required_intake, "promoted_memory_ids", None) or []) + len(
            getattr(report.observations, "promoted_memory_ids", None) or []
        )
        delivered = int(outbox.get("delivered_count") or 0)
        failed = int(outbox.get("retryable_failure_count") or 0) + int(outbox.get("dead_letter_count") or 0)
        if report.skipped_reason or promoted or delivered or failed or outbox.get("errors"):
            notes.append(
                f"{uid}:skipped={report.skipped_reason} promoted={promoted} delivered={delivered} failed={failed}"
            )
    return notes


def _note_enrichment_backoff(row_id: str, settled: bool, now: float) -> None:
    if settled:
        _enrichment_backoff.pop(row_id, None)
        return
    prev = _enrichment_backoff.get(row_id, (0.0, 0.0))[1]
    delay = min(ENRICHMENT_MAX_BACKOFF_S, max(ENRICHMENT_MIN_BACKOFF_S, 2 * prev))
    _enrichment_backoff[row_id] = (now + delay, delay)


def run_enrichment_pull_once(limit: int = 2) -> list[str]:
    from database.outbox import Claim, Outcome
    from database.outbox_firestore import ENRICHMENT_OUTBOX
    from utils.enrichment import outbox as rows
    from utils.enrichment.consumer import EnrichmentConsumer
    from utils.workers.consumer import _count, _process

    consumer = EnrichmentConsumer(ENRICHMENT_OUTBOX)
    now = time.time()
    for row_id in [k for k, (nb, d) in _enrichment_backoff.items() if nb + ENRICHMENT_MAX_BACKOFF_S + d < now]:
        _enrichment_backoff.pop(row_id, None)

    outcomes: list[str] = []
    for row_id, row in rows.due_rows(now=now, limit=ENRICHMENT_SCAN_ROWS):
        if _enrichment_backoff.get(row_id, (0.0, 0.0))[0] > now:
            continue
        claimed = ENRICHMENT_OUTBOX.claim_key(row_id, row["task_token"], consumer.lease_seconds, now=now)
        if not isinstance(claimed, Claim):
            if claimed in (Outcome.STALE, Outcome.BUSY):
                _note_enrichment_backoff(row_id, False, now)
            continue
        result = _count(consumer, _process(consumer, ENRICHMENT_OUTBOX, claimed, now))
        settled = result.outcome in (Outcome.DONE, Outcome.DISCARDED, Outcome.DEFERRED)
        _note_enrichment_backoff(row_id, settled, time.time())
        outcomes.append(f"{result.outcome.value}:{result.reason.value}")
        if len(outcomes) >= limit:
            break
        now = time.time()
    return outcomes


def _v3_wakes_path() -> Path:
    explicit = os.getenv("OMI_V3_WAKES_FILE", "").strip()
    if explicit:
        return Path(explicit)
    state_root = os.getenv("OMI_HARNESS_STATE_ROOT", "/data/omi-state").strip() or "/data/omi-state"
    return Path(state_root) / "v3-wakes.json"


def _read_v3_wakes() -> dict[str, float]:
    path = _v3_wakes_path()
    try:
        return {k: float(v) for k, v in json.loads(path.read_text(encoding="utf-8")).items()}
    except FileNotFoundError:
        return {}


def _write_v3_wakes(wakes: dict[str, float]) -> None:
    path = _v3_wakes_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(wakes), encoding="utf-8")
    os.replace(tmp, path)


def _local_v3_enqueue(uid: str, *, at: datetime | None = None, manual_end_id: str | None = None) -> None:
    when = (at or datetime.now(timezone.utc)).timestamp()
    with _v3_wakes_lock:
        wakes = _read_v3_wakes()
        if uid not in wakes or when < wakes[uid]:
            wakes[uid] = when
            _write_v3_wakes(wakes)
    logger.debug("event=v3_enqueue outcome=local uid=%s manual_end=%s", uid, bool(manual_end_id))


def _take_due_v3_wakes(now: float) -> set[str]:
    with _v3_wakes_lock:
        wakes = _read_v3_wakes()
        due = {uid for uid, when in wakes.items() if when <= now}
        if due:
            _write_v3_wakes({uid: when for uid, when in wakes.items() if uid not in due})
    return due


def install_v3_local_enqueue() -> None:
    from utils.conversations.v3 import service, triggers

    triggers.enqueue = _local_v3_enqueue
    service.enqueue = _local_v3_enqueue


async def run_v3_reconcile_once() -> dict[str, str]:
    from google.cloud.firestore_v1 import FieldFilter
    from database import conversations_v3 as store
    from utils.conversations.v3 import service

    client = store.get_firestore_client()
    pending: set[str] = set()
    for field in ("v3_pending", "v3_process_pending"):
        query = client.collection_group("conversations").where(filter=FieldFilter(field, "==", True)).limit(1000)
        for doc in query.stream():
            parts = doc.reference.path.split("/")
            if len(parts) == 4 and parts[0] == "users":
                pending.add(parts[1])

    opened: set[str] = set()
    for doc in client.collection_group("conversation_v3_leases").stream():
        parts = doc.reference.path.split("/")
        if len(parts) == 4 and parts[0] == "users" and parts[3] == "builder" and (doc.to_dict() or {}).get("open_id"):
            opened.add(parts[1])

    due = _take_due_v3_wakes(time.time())
    outcomes: dict[str, str] = {}
    for uid in sorted(pending | opened | due):
        why = "".join(flag for flag, group in (("m", pending), ("o", opened), ("w", due)) if uid in group)
        try:
            outcomes[uid] = f"{await service.reconcile(uid)}[{why}]"
        except Exception:
            if uid in due:
                _local_v3_enqueue(uid)
            raise
    return outcomes


async def run_daily_summary_once() -> dict[str, Any]:
    import daily_summary_defaults
    from utils.other.notifications import should_run_job, start_cron_job
    from utils.redis_memory_health import run_scheduled_check

    defaults = daily_summary_defaults.load_from_env()
    daily_summary_defaults.install_backend_defaults(defaults)
    seeded = daily_summary_defaults.seed_missing_daily_summary_defaults(defaults)
    if seeded:
        logger.info(
            "event=daily_summary_defaults_seeded count=%d hour=%d time_zone=%s users=%s",
            len(seeded),
            defaults.hour,
            defaults.time_zone,
            seeded,
        )
    if should_run_job():
        await start_cron_job()
    run_scheduled_check()
    return {"seeded": seeded, "hour": defaults.hour, "time_zone": defaults.time_zone}


class _HealthState:
    def __init__(self) -> None:
        self.ready = False
        self.bootstrap: dict[str, str] = {}
        self.last_error: str | None = None


def _start_health_server(state: _HealthState, port: int) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path.split("?", 1)[0] not in ("/health", "/ready"):
                self.send_response(404)
                self.end_headers()
                return
            payload = json.dumps(
                {
                    "status": "ok" if state.ready else "starting",
                    "ready": state.ready,
                    "bootstrap": state.bootstrap,
                    "error": state.last_error,
                }
            ).encode("utf-8")
            self.send_response(200 if state.ready else 503)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    threading.Thread(target=server.serve_forever, name="scheduler-health", daemon=True).start()
    return server


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name, "").strip()
    return float(raw) if raw else default


def _run_loop(name: str, interval: float, stop_event: threading.Event, fn: Any) -> None:
    if interval <= 0:
        logger.info("event=scheduler_loop loop=%s outcome=disabled", name)
        return
    logger.info("event=scheduler_loop loop=%s outcome=started interval_s=%.1f", name, interval)
    while not stop_event.is_set():
        started = time.monotonic()
        try:
            res = fn()
            if res:
                logger.info("event=scheduler_tick loop=%s result=%s seconds=%.2f", name, res, time.monotonic() - started)
        except Exception as exc:
            logger.exception("event=scheduler_tick loop=%s outcome=error error=%s", name, type(exc).__name__)
        stop_event.wait(interval)


def _bootstrap_with_retry(state: _HealthState, stop_event: threading.Event) -> None:
    import typesense_bootstrap

    while not stop_event.is_set():
        result = typesense_bootstrap.ensure_all()
        state.bootstrap = result
        errors = {k: v for k, v in result.items() if v.startswith("error:")}
        if not errors:
            state.ready = True
            state.last_error = None
            logger.info("event=scheduler_bootstrap outcome=ready details=%s", result)
            return
        state.last_error = "; ".join(f"{k}={v}" for k, v in errors.items())
        logger.warning("event=scheduler_bootstrap outcome=retrying details=%s", result)
        stop_event.wait(2.0)


def serve() -> int:
    _init_storage_and_drop_privileges()
    _init_backend_runtime()
    install_v3_local_enqueue()

    state = _HealthState()
    port = int(os.getenv("SCHEDULER_PORT", str(DEFAULT_PORT)))
    server = _start_health_server(state, port)

    stop_event = threading.Event()

    def _handle_signal(_signum: int, _frame: Any) -> None:
        stop_event.set()

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    _bootstrap_with_retry(state, stop_event)
    if stop_event.is_set():
        server.shutdown()
        return 0

    threads = [
        threading.Thread(
            target=_run_loop,
            args=(
                "memory_maintenance",
                _env_float("MEMORY_MAINTENANCE_INTERVAL_SECONDS", 300.0),
                stop_event,
                run_memory_maintenance_once,
            ),
            daemon=True,
        ),
        threading.Thread(
            target=_run_loop,
            args=(
                "enrichment_pull",
                _env_float("ENRICHMENT_PULL_INTERVAL_SECONDS", 15.0),
                stop_event,
                run_enrichment_pull_once,
            ),
            daemon=True,
        ),
        threading.Thread(
            target=_run_loop,
            args=(
                "v3_reconcile",
                _env_float("V3_RECONCILE_INTERVAL_SECONDS", 20.0),
                stop_event,
                lambda: asyncio.run(run_v3_reconcile_once()),
            ),
            daemon=True,
        ),
        threading.Thread(
            target=_run_loop,
            args=(
                "daily_summary",
                _env_float("DAILY_SUMMARY_INTERVAL_SECONDS", 900.0),
                stop_event,
                lambda: asyncio.run(run_daily_summary_once()),
            ),
            daemon=True,
        ),
    ]
    for t in threads:
        t.start()

    while not stop_event.is_set():
        stop_event.wait(1.0)

    server.shutdown()
    server.server_close()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="omi-selfhost background scheduler")
    parser.add_argument(
        "--once",
        choices=("bootstrap", "memory-maintenance", "enrichment-pull", "v3-reconcile", "daily-summary"),
        help="Run a single job once and exit",
    )
    parser.add_argument("uids", nargs="*", help="Optional UIDs for memory-maintenance --once")
    args = parser.parse_args(argv)

    if not args.once:
        return serve()

    _init_storage_and_drop_privileges()
    _init_backend_runtime()
    if args.once == "bootstrap":
        import typesense_bootstrap

        res = typesense_bootstrap.ensure_all()
        print(json.dumps(res))
        return 1 if any(v.startswith("error:") for v in res.values()) else 0
    if args.once == "memory-maintenance":
        print(json.dumps(run_memory_maintenance_once(args.uids or None)))
        return 0
    if args.once == "enrichment-pull":
        print(json.dumps(run_enrichment_pull_once()))
        return 0
    if args.once == "v3-reconcile":
        install_v3_local_enqueue()
        print(json.dumps(asyncio.run(run_v3_reconcile_once())))
        return 0
    if args.once == "daily-summary":
        summary = asyncio.run(run_daily_summary_once())
        print(json.dumps({"status": "ok", **summary}))
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
