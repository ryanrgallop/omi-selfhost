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
   - **Daily summaries** (`DAILY_SUMMARY_INTERVAL_SECONDS=900`, `DAILY_SUMMARY_HOUR=21`, `DAILY_SUMMARY_TIMEZONE=UTC`): seeds missing per-user daily-summary defaults (`daily_summary_enabled=true`, `daily_summary_hour_local=DAILY_SUMMARY_HOUR`, `time_zone=DAILY_SUMMARY_TIMEZONE`) without overwriting any user-configured value, then runs Omi's scheduled daily summary and notification job (`start_cron_job`).
3. **Internal Task Auth, Loopback Queue & Daily-Summary Defaults** (`asgi_shim.py`, `local_task_auth.py`, `local_cloud_tasks.py`, `daily_summary_defaults.py`)
   - Wraps `main:app` for `omi-backend` and `omi-finalizer` with HMAC-SHA256 task-route verification and loopback-only (`127.0.0.1`) Cloud Tasks delivery for `AUDIO_MERGE_TASKS_QUEUE` and `LISTEN_FINALIZATION_TASKS_QUEUE`.
   - Applies `DAILY_SUMMARY_HOUR` and `DAILY_SUMMARY_TIMEZONE` to new native-auth users at registration time and via `database.notifications.DEFAULT_DAILY_SUMMARY_HOUR_LOCAL` (shared through `${OMI_HARNESS_STATE_ROOT}/daily-summary-defaults.json`).
   - **Precedence:** Explicit per-user settings (`PATCH /v1/users/daily-summary-settings`, `PUT /v1/users/time-zone`, `POST /v1/users/fcm-token`, including `enabled=false` or `hour=0`) always take precedence over `.env` defaults. Changing `DAILY_SUMMARY_HOUR` or `DAILY_SUMMARY_TIMEZONE` affects newly registered users and any user document still missing those fields.

## One-Shot CLI

```bash
docker compose exec scheduler python3 /opt/scheduler/scheduler.py --once bootstrap
docker compose exec scheduler python3 /opt/scheduler/scheduler.py --once memory-maintenance
docker compose exec scheduler python3 /opt/scheduler/scheduler.py --once daily-summary
```
