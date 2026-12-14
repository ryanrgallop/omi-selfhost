from __future__ import annotations

import functools
import json
import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

logger = logging.getLogger("omi_selfhost.daily_summary_defaults")

DEFAULT_DAILY_SUMMARY_HOUR = 21
DEFAULT_DAILY_SUMMARY_TIMEZONE = "UTC"
DEFAULTS_FILENAME = "daily-summary-defaults.json"
_UNSCHEDULABLE_ZONES = frozenset({"Factory", "localtime"})


@dataclass(frozen=True)
class DailySummaryDefaults:
    hour: int = DEFAULT_DAILY_SUMMARY_HOUR
    time_zone: str = DEFAULT_DAILY_SUMMARY_TIMEZONE


def is_valid_timezone(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    name = value.strip()
    if not name or name in _UNSCHEDULABLE_ZONES:
        return False
    try:
        from models.time_zone_admission import is_schedulable_time_zone

        return bool(is_schedulable_time_zone(name))
    except ImportError:
        pass
    try:
        import pytz

        pytz.timezone(name)
        return True
    except ImportError:
        pass
    except Exception:
        return False
    try:
        ZoneInfo(name)
        return True
    except (ZoneInfoNotFoundError, ValueError):
        return False


def _parse_hour(raw: Any, fallback: int) -> int:
    if raw is None or isinstance(raw, bool):
        return fallback
    text = str(raw).strip()
    if not text:
        return fallback
    try:
        value = int(text)
    except ValueError:
        logger.warning("Invalid DAILY_SUMMARY_HOUR=%r; falling back to %d", raw, fallback)
        return fallback
    if not (0 <= value <= 23):
        logger.warning("Out-of-range DAILY_SUMMARY_HOUR=%d (must be 0-23); falling back to %d", value, fallback)
        return fallback
    return value


def _parse_timezone(raw: Any, fallback: str) -> str:
    if not isinstance(raw, str) or not raw.strip():
        return fallback
    name = raw.strip()
    if not is_valid_timezone(name):
        logger.warning("Invalid DAILY_SUMMARY_TIMEZONE=%r; falling back to %s", raw, fallback)
        return fallback
    return name


def _defaults_state_path(environ: Mapping[str, str] | None = None) -> Path:
    env = os.environ if environ is None else environ
    explicit = env.get("OMI_DAILY_SUMMARY_DEFAULTS_FILE", "").strip()
    if explicit:
        return Path(explicit)
    state_root = env.get("OMI_HARNESS_STATE_ROOT", "/data/omi-state").strip() or "/data/omi-state"
    return Path(state_root) / DEFAULTS_FILENAME


def _read_shared_defaults(environ: Mapping[str, str] | None = None) -> dict[str, Any]:
    path = _defaults_state_path(environ)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, OSError, ValueError):
        return {}


def save_shared_defaults(
    defaults: DailySummaryDefaults,
    *,
    environ: Mapping[str, str] | None = None,
) -> Path | None:
    path = _defaults_state_path(environ)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps({"hour": defaults.hour, "time_zone": defaults.time_zone}) + "\n",
            encoding="utf-8",
        )
        os.replace(tmp, path)
        return path
    except OSError as exc:
        logger.warning("Could not persist shared daily-summary defaults to %s: %s", path, exc)
        return None


def load_from_env(environ: Mapping[str, str] | None = None) -> DailySummaryDefaults:
    env = os.environ if environ is None else environ
    hour = _parse_hour(env.get("DAILY_SUMMARY_HOUR"), DEFAULT_DAILY_SUMMARY_HOUR)
    tz = _parse_timezone(env.get("DAILY_SUMMARY_TIMEZONE"), DEFAULT_DAILY_SUMMARY_TIMEZONE)
    return DailySummaryDefaults(hour=hour, time_zone=tz)


def load_effective_defaults(environ: Mapping[str, str] | None = None) -> DailySummaryDefaults:
    env = os.environ if environ is None else environ
    shared = _read_shared_defaults(env)

    shared_hour = _parse_hour(shared.get("hour"), DEFAULT_DAILY_SUMMARY_HOUR)
    shared_tz = _parse_timezone(shared.get("time_zone"), DEFAULT_DAILY_SUMMARY_TIMEZONE)

    raw_hour = env.get("DAILY_SUMMARY_HOUR")
    raw_tz = env.get("DAILY_SUMMARY_TIMEZONE")
    hour = _parse_hour(raw_hour, shared_hour) if raw_hour and raw_hour.strip() else shared_hour
    tz = _parse_timezone(raw_tz, shared_tz) if raw_tz and raw_tz.strip() else shared_tz
    return DailySummaryDefaults(hour=hour, time_zone=tz)


def compute_missing_defaults(
    user_data: Mapping[str, Any],
    defaults: DailySummaryDefaults,
) -> dict[str, Any]:
    patch: dict[str, Any] = {}
    if not isinstance(user_data.get("daily_summary_enabled"), bool):
        patch["daily_summary_enabled"] = True
    hour = user_data.get("daily_summary_hour_local")
    if not isinstance(hour, (int, float)) or isinstance(hour, bool):
        patch["daily_summary_hour_local"] = defaults.hour
    if not is_valid_timezone(user_data.get("time_zone")):
        patch["time_zone"] = defaults.time_zone
    return patch


def _snapshot_dict(snapshot: Any) -> dict[str, Any]:
    if not getattr(snapshot, "exists", False):
        return {}
    raw = snapshot.to_dict()
    return raw if isinstance(raw, dict) else {}


def _is_deletion_blocked(uid: str) -> bool:
    try:
        from database.account_deletion_marker import account_deletion_blocks_user_work

        return bool(account_deletion_blocks_user_work(uid))
    except ImportError:
        return False
    except Exception:
        return False


def seed_user_daily_summary_defaults(
    uid: str,
    defaults: DailySummaryDefaults | None = None,
    *,
    firestore_client: Any = None,
) -> dict[str, Any]:
    if not uid or _is_deletion_blocked(uid):
        return {}
    resolved = defaults or load_effective_defaults()
    if firestore_client is None:
        from database._client import get_firestore_client

        firestore_client = get_firestore_client()

    user_ref = firestore_client.collection("users").document(uid)

    if hasattr(firestore_client, "transaction"):
        try:
            from google.cloud import firestore
        except ImportError:
            firestore = None
        if firestore is not None:
            applied: dict[str, Any] = {}

            @firestore.transactional
            def _txn_seed(transaction: Any) -> dict[str, Any]:
                snapshot = user_ref.get(transaction=transaction)
                current = _snapshot_dict(snapshot)
                patch = compute_missing_defaults(current, resolved)
                if not patch:
                    return {}
                if getattr(snapshot, "exists", False):
                    transaction.update(user_ref, patch)
                else:
                    transaction.create(user_ref, patch)
                return patch

            try:
                from database.firestore_transaction_retry import run_with_transaction_contention_retry

                applied = (
                    run_with_transaction_contention_retry(
                        firestore_client.transaction,
                        _txn_seed,
                        operation_name="selfhost_daily_summary_defaults_seed",
                    )
                    or {}
                )
            except ImportError:
                applied = _txn_seed(firestore_client.transaction()) or {}
            return applied

    snapshot = user_ref.get()
    current = _snapshot_dict(snapshot)
    patch = compute_missing_defaults(current, resolved)
    if not patch:
        return {}
    user_ref.set(patch, merge=True)
    return patch


def seed_missing_daily_summary_defaults(
    defaults: DailySummaryDefaults | None = None,
    *,
    firestore_client: Any = None,
    uids: list[str] | None = None,
) -> list[str]:
    resolved = defaults or load_effective_defaults()
    if firestore_client is None:
        from database._client import get_firestore_client

        firestore_client = get_firestore_client()

    seeded: list[str] = []
    if uids is not None:
        for uid in uids:
            applied = seed_user_daily_summary_defaults(uid, resolved, firestore_client=firestore_client)
            if applied:
                seeded.append(f"{uid}:{','.join(sorted(applied))}")
        return seeded

    for doc in firestore_client.collection("users").stream():
        uid = str(doc.id)
        if _is_deletion_blocked(uid):
            continue
        raw = doc.to_dict()
        current = raw if isinstance(raw, dict) else {}
        if not compute_missing_defaults(current, resolved):
            continue
        try:
            applied = seed_user_daily_summary_defaults(uid, resolved, firestore_client=firestore_client)
        except Exception as exc:
            logger.warning("Failed to seed daily summary defaults for uid=%s: %s", uid, exc)
            continue
        if applied:
            seeded.append(f"{uid}:{','.join(sorted(applied))}")
    return seeded


def install_backend_defaults(
    defaults: DailySummaryDefaults | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> DailySummaryDefaults:
    resolved = defaults or load_effective_defaults(environ)

    try:
        import database.notifications as notification_db

        notification_db.DEFAULT_DAILY_SUMMARY_HOUR_LOCAL = resolved.hour
    except ImportError:
        pass

    try:
        from utils import selfhost_auth
    except ImportError:
        return resolved

    orig_register = getattr(selfhost_auth, "register_user", None)
    if orig_register is not None and not getattr(orig_register, "_omi_daily_summary_defaults_wrapped", False):

        @functools.wraps(orig_register)
        def _register_with_daily_summary_defaults(*args: Any, **kwargs: Any) -> Any:
            bundle = orig_register(*args, **kwargs)
            uid = bundle.get("uid") if isinstance(bundle, Mapping) else None
            if uid:
                current_defaults = defaults or load_effective_defaults(kwargs.get("environ"))
                try:
                    import database.notifications as notification_db

                    notification_db.DEFAULT_DAILY_SUMMARY_HOUR_LOCAL = current_defaults.hour
                except ImportError:
                    pass
                try:
                    seed_user_daily_summary_defaults(
                        str(uid),
                        current_defaults,
                        firestore_client=kwargs.get("firestore_client"),
                    )
                except Exception as exc:
                    logger.warning("Failed to seed daily summary defaults for new user uid=%s: %s", uid, exc)
            return bundle

        _register_with_daily_summary_defaults._omi_daily_summary_defaults_wrapped = True  # type: ignore[attr-defined]
        selfhost_auth.register_user = _register_with_daily_summary_defaults

    return resolved
