from __future__ import annotations

import importlib
import json
import sys
import types
from pathlib import Path

import pytest

SCHEDULER_DIR = Path(__file__).resolve().parents[1]
if str(SCHEDULER_DIR) not in sys.path:
    sys.path.insert(0, str(SCHEDULER_DIR))

import local_cloud_tasks  # noqa: E402
import local_task_auth  # noqa: E402
import typesense_bootstrap  # noqa: E402


def test_local_task_auth_mint_verify_and_reject(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OMI_LOCAL_TASKS_SECRET_FILE", raising=False)
    monkeypatch.delenv("OMI_LOCAL_TASKS_SECRET", raising=False)
    monkeypatch.setenv("OMI_AUTH_JWT_SECRET", "unit-test-jwt-secret-with-plenty-of-length")

    secret = local_task_auth.load_secret()
    assert secret is not None and len(secret) == 32

    token = local_task_auth.mint(
        secret,
        "http://127.0.0.1:8080/v1/conversation-finalization-jobs/run",
        "omi-finalizer@omi-selfhost.iam.gserviceaccount.com",
    )
    claims = local_task_auth.verify(
        secret,
        token,
        "http://127.0.0.1:8080/v1/conversation-finalization-jobs/run",
    )
    assert claims["email"] == "omi-finalizer@omi-selfhost.iam.gserviceaccount.com"
    assert claims["email_verified"] is True

    with pytest.raises(ValueError):
        local_task_auth.verify(secret, token, "http://127.0.0.1:8080/wrong-audience")

    with pytest.raises(ValueError):
        local_task_auth.verify(secret, token + "tampered", "http://127.0.0.1:8080/v1/conversation-finalization-jobs/run")


def test_local_cloud_tasks_rejects_non_loopback_and_unconfigured_queue(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SYNC_TASKS_PROJECT", "omi-selfhost")
    monkeypatch.setenv("SYNC_TASKS_LOCATION", "us-local1")
    monkeypatch.setenv("LISTEN_FINALIZATION_TASKS_QUEUE", "conversation-finalization")

    fake_exc = types.ModuleType("google.api_core.exceptions")
    fake_exc.AlreadyExists = type("AlreadyExists", (Exception,), {})
    google_mod = types.ModuleType("google")
    api_core_mod = types.ModuleType("google.api_core")
    api_core_mod.exceptions = fake_exc
    google_mod.api_core = api_core_mod
    monkeypatch.setitem(sys.modules, "google", google_mod)
    monkeypatch.setitem(sys.modules, "google.api_core", api_core_mod)
    monkeypatch.setitem(sys.modules, "google.api_core.exceptions", fake_exc)

    tasks = local_cloud_tasks.LocalCloudTasks(b"test-secret")
    parent = tasks.queue_path("omi-selfhost", "us-local1", "conversation-finalization")
    assert parent in local_cloud_tasks.served_queues()

    bad_task = types.SimpleNamespace(
        name=tasks.task_path("omi-selfhost", "us-local1", "conversation-finalization", "job-1"),
        schedule_time=None,
        http_request=types.SimpleNamespace(
            url="http://evil.example.com/run",
            body=b"{}",
            oidc_token=types.SimpleNamespace(
                audience="http://127.0.0.1:8080/run",
                service_account_email="omi@omi-selfhost.iam.gserviceaccount.com",
            ),
        ),
    )
    with pytest.raises(RuntimeError, match="127.0.0.1"):
        tasks.create_task(parent=parent, task=bad_task)

    wrong_parent = tasks.queue_path("omi-selfhost", "us-local1", "other-queue")
    with pytest.raises(RuntimeError, match="serves only"):
        tasks.create_task(parent=wrong_parent, task=bad_task)


def test_typesense_schema_overrides(tmp_path: Path) -> None:
    schema_path = tmp_path / "conversations.schema"
    schema_path.write_text(
        json.dumps(
            {
                "name": "conversations",
                "fields": [
                    {"name": "id", "type": "string"},
                    {"name": "geolocation", "type": "object", "optional": True},
                    {"name": "structured.category", "type": "string", "optional": False},
                ],
            }
        ),
        encoding="utf-8",
    )
    loaded = typesense_bootstrap.load_conversations_schema(schema_path)
    by_name = {f["name"]: f for f in loaded["fields"]}
    assert by_name["geolocation"]["type"] == "geopoint"
    assert by_name["structured.category"]["optional"] is True
    importlib.invalidate_caches()
