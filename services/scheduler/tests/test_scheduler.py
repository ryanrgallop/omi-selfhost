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

import daily_summary_defaults  # noqa: E402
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


class _FakeSnapshot:
    def __init__(self, doc_id: str, data: dict | None) -> None:
        self.id = doc_id
        self._data = dict(data) if data is not None else None
        self.exists = data is not None

    def to_dict(self) -> dict | None:
        return dict(self._data) if self._data is not None else None


class _FakeDocRef:
    def __init__(self, store: dict[str, dict], doc_id: str) -> None:
        self._store = store
        self.id = doc_id

    def get(self, transaction: object | None = None) -> _FakeSnapshot:
        return _FakeSnapshot(self.id, self._store.get(self.id))

    def set(self, data: dict, merge: bool = False) -> None:
        if merge and self.id in self._store:
            self._store[self.id].update(data)
        else:
            self._store[self.id] = dict(data)

    def update(self, data: dict) -> None:
        self._store[self.id].update(data)

    def create(self, data: dict) -> None:
        self._store[self.id] = dict(data)


class _FakeCollection:
    def __init__(self, store: dict[str, dict]) -> None:
        self._store = store

    def document(self, doc_id: str) -> _FakeDocRef:
        return _FakeDocRef(self._store, doc_id)

    def stream(self) -> list[_FakeSnapshot]:
        return [_FakeSnapshot(uid, data) for uid, data in self._store.items()]


class _FakeFirestore:
    def __init__(self, users: dict[str, dict]) -> None:
        self.users = users

    def collection(self, name: str) -> _FakeCollection:
        assert name == "users"
        return _FakeCollection(self.users)


def test_daily_summary_defaults_env_and_shared_state(tmp_path: Path) -> None:
    defaults_file = tmp_path / "daily-summary-defaults.json"
    env = {"OMI_DAILY_SUMMARY_DEFAULTS_FILE": str(defaults_file)}

    fallback = daily_summary_defaults.load_from_env({})
    assert fallback == daily_summary_defaults.DailySummaryDefaults(hour=21, time_zone="UTC")

    parsed = daily_summary_defaults.load_from_env(
        {"DAILY_SUMMARY_HOUR": "19", "DAILY_SUMMARY_TIMEZONE": "America/Los_Angeles"}
    )
    assert parsed == daily_summary_defaults.DailySummaryDefaults(hour=19, time_zone="America/Los_Angeles")

    invalid = daily_summary_defaults.load_from_env(
        {"DAILY_SUMMARY_HOUR": "25", "DAILY_SUMMARY_TIMEZONE": "Not/A_Zone"}
    )
    assert invalid == daily_summary_defaults.DailySummaryDefaults(hour=21, time_zone="UTC")

    daily_summary_defaults.save_shared_defaults(parsed, environ=env)
    from_shared = daily_summary_defaults.load_effective_defaults(env)
    assert from_shared == parsed

    overridden = daily_summary_defaults.load_effective_defaults(
        {**env, "DAILY_SUMMARY_HOUR": "0", "DAILY_SUMMARY_TIMEZONE": "Europe/London"}
    )
    assert overridden == daily_summary_defaults.DailySummaryDefaults(hour=0, time_zone="Europe/London")


def test_daily_summary_defaults_seed_preserves_user_preferences() -> None:
    defaults = daily_summary_defaults.DailySummaryDefaults(hour=19, time_zone="America/Los_Angeles")
    fake_db = _FakeFirestore(
        {
            "u-new": {"uid": "u-new", "email": "new@example.com"},
            "u-opted-out": {
                "uid": "u-opted-out",
                "daily_summary_enabled": False,
                "daily_summary_hour_local": 0,
                "time_zone": "Europe/London",
            },
            "u-tz-only": {
                "uid": "u-tz-only",
                "time_zone": "America/New_York",
            },
            "u-bad-tz": {
                "uid": "u-bad-tz",
                "daily_summary_enabled": True,
                "daily_summary_hour_local": 8,
                "time_zone": "Invalid/Zone",
            },
        }
    )

    seeded = daily_summary_defaults.seed_missing_daily_summary_defaults(defaults, firestore_client=fake_db)
    assert sorted(seeded) == [
        "u-bad-tz:time_zone",
        "u-new:daily_summary_enabled,daily_summary_hour_local,time_zone",
        "u-tz-only:daily_summary_enabled,daily_summary_hour_local",
    ]
    assert fake_db.users["u-new"]["daily_summary_enabled"] is True
    assert fake_db.users["u-new"]["daily_summary_hour_local"] == 19
    assert fake_db.users["u-new"]["time_zone"] == "America/Los_Angeles"

    assert fake_db.users["u-opted-out"]["daily_summary_enabled"] is False
    assert fake_db.users["u-opted-out"]["daily_summary_hour_local"] == 0
    assert fake_db.users["u-opted-out"]["time_zone"] == "Europe/London"

    assert fake_db.users["u-tz-only"]["time_zone"] == "America/New_York"
    assert fake_db.users["u-tz-only"]["daily_summary_hour_local"] == 19
    assert fake_db.users["u-tz-only"]["daily_summary_enabled"] is True

    assert fake_db.users["u-bad-tz"]["daily_summary_hour_local"] == 8
    assert fake_db.users["u-bad-tz"]["time_zone"] == "America/Los_Angeles"

    assert daily_summary_defaults.seed_missing_daily_summary_defaults(defaults, firestore_client=fake_db) == []


def test_install_backend_defaults_wires_notifications_and_registration(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_db = _FakeFirestore({})

    fake_notifications = types.ModuleType("database.notifications")
    fake_notifications.DEFAULT_DAILY_SUMMARY_HOUR_LOCAL = 22
    fake_database = types.ModuleType("database")
    fake_database.notifications = fake_notifications

    fake_selfhost_auth = types.ModuleType("utils.selfhost_auth")

    def _register_user(email: str, password: str, *, firestore_client: object | None = None, **_kwargs: object) -> dict:
        uid = "u-registered"
        assert firestore_client is not None
        firestore_client.collection("users").document(uid).set({"uid": uid, "email": email}, merge=True)
        return {"uid": uid, "email": email}

    fake_selfhost_auth.register_user = _register_user
    fake_utils = types.ModuleType("utils")
    fake_utils.selfhost_auth = fake_selfhost_auth

    monkeypatch.setitem(sys.modules, "database", fake_database)
    monkeypatch.setitem(sys.modules, "database.notifications", fake_notifications)
    monkeypatch.setitem(sys.modules, "utils", fake_utils)
    monkeypatch.setitem(sys.modules, "utils.selfhost_auth", fake_selfhost_auth)

    defaults = daily_summary_defaults.DailySummaryDefaults(hour=20, time_zone="America/Chicago")
    daily_summary_defaults.install_backend_defaults(defaults)
    daily_summary_defaults.install_backend_defaults(defaults)

    assert fake_notifications.DEFAULT_DAILY_SUMMARY_HOUR_LOCAL == 20

    bundle = fake_selfhost_auth.register_user("a@example.com", "secret-pass", firestore_client=fake_db)
    assert bundle["uid"] == "u-registered"
    assert fake_db.users["u-registered"]["daily_summary_enabled"] is True
    assert fake_db.users["u-registered"]["daily_summary_hour_local"] == 20
    assert fake_db.users["u-registered"]["time_zone"] == "America/Chicago"
