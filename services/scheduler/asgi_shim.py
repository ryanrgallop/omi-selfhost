from __future__ import annotations

import hashlib
import hmac
import os


def _derive_secret_if_missing(env_name: str, purpose: bytes) -> None:
    if os.environ.get(env_name, "").strip():
        return
    jwt_secret = os.environ.get("OMI_AUTH_JWT_SECRET", "").strip()
    if jwt_secret:
        os.environ[env_name] = hmac.new(
            jwt_secret.encode("utf-8"),
            purpose,
            hashlib.sha256,
        ).hexdigest()


_derive_secret_if_missing("MEMORY_V3_CURSOR_SECRET", b"omi-selfhost-memory-cursor-v1")
_derive_secret_if_missing("METRICS_SECRET", b"omi-selfhost-metrics-v1")

import local_task_auth  # noqa: E402

local_task_auth.install()

import local_cloud_tasks  # noqa: E402

local_cloud_tasks.install()

import daily_summary_defaults  # noqa: E402

daily_summary_defaults.install_backend_defaults()

from main import app  # noqa: E402,F401
