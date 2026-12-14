# scheduler

Lightweight background scheduler and startup bootstrapper for `omi-selfhost` (zero host LaunchAgents required).

## Responsibilities

1. **Startup Bootstrap** (`typesense_bootstrap.py`)
   - Creates the Typesense `conversations` collection from `/app/typesense/conversations.schema` with self-hosted compatibility fixes (`geolocation` as `geopoint`, `structured.category` optional).
   - Seeds `memory_control/global_read_gate` in Kor if absent so memory search endpoints are enabled out of the box.
   - Initializes shared local blob storage ownership (`OMI_LOCAL_STORAGE_ROOT`) before dropping privileges to uid/gid `10001`.
2. **Periodic Background Jobs** (`scheduler.py`)
   - **Memory maintenance** (`MEMORY_MAINTENANCE_INTERVAL_SECONDS=300`): promotes short-term memories to canonical long-term memories and drains the vector sync outbox.
   - **Enrichment outbox drain** (`ENRICHMENT_PULL_INTERVAL_SECONDS=15`): processes pending synced-recording enrichment jobs with exponential backoff.
   - **Conversations v3 reconciler** (`V3_RECONCILE_INTERVAL_SECONDS=20`): reconciles pending and open v3 conversations with durable wake tracking.
   - **Daily summaries** (`DAILY_SUMMARY_INTERVAL_SECONDS=900`): runs Omi's scheduled daily summary and notification job (`start_cron_job`).
3. **Internal Task Auth & Loopback Queue** (`asgi_shim.py`, `local_task_auth.py`, `local_cloud_tasks.py`)
   - Wraps `main:app` for `omi-backend` and `omi-finalizer` with HMAC-SHA256 task-route verification and loopback-only (`127.0.0.1`) Cloud Tasks delivery for `AUDIO_MERGE_TASKS_QUEUE` and `LISTEN_FINALIZATION_TASKS_QUEUE`.

## One-Shot CLI

```bash
docker compose exec scheduler python3 /opt/scheduler/scheduler.py --once bootstrap
docker compose exec scheduler python3 /opt/scheduler/scheduler.py --once memory-maintenance
docker compose exec scheduler python3 /opt/scheduler/scheduler.py --once daily-summary
```
