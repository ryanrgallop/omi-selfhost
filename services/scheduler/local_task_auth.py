from __future__ import annotations

import hashlib
import hmac
import os
import time
from pathlib import Path
from typing import Any

PREFIX = "omi-task:v1"
MAX_TTL_SECONDS = 600
SECRET_FILE_ENV = "OMI_LOCAL_TASKS_SECRET_FILE"
SECRET_ENV = "OMI_LOCAL_TASKS_SECRET"
JWT_SECRET_ENV = "OMI_AUTH_JWT_SECRET"


def load_secret(path: str | None = None) -> bytes | None:
    secret_path = path or os.environ.get(SECRET_FILE_ENV, "").strip()
    if secret_path and Path(secret_path).is_file():
        data = Path(secret_path).read_text(encoding="utf-8").strip().encode("utf-8")
        if data:
            return data

    direct = os.environ.get(SECRET_ENV, "").strip()
    if direct:
        return direct.encode("utf-8")

    jwt_secret = os.environ.get(JWT_SECRET_ENV, "").strip()
    if jwt_secret:
        return hmac.new(
            jwt_secret.encode("utf-8"),
            b"omi-selfhost-local-tasks-v1",
            hashlib.sha256,
        ).digest()
    return None


def _mac(secret: bytes, audience: str, identity: str, expires: int) -> str:
    payload = f"{audience}\n{identity}\n{expires}".encode("utf-8")
    return hmac.new(secret, payload, hashlib.sha256).hexdigest()


def mint(secret: bytes, audience: str, identity: str, ttl: int = 300) -> str:
    if ":" in identity or not identity or not audience:
        raise ValueError("audience and identity required; identity must not contain ':'")
    expires = int(time.time()) + min(max(1, ttl), MAX_TTL_SECONDS)
    return f"{PREFIX}:{identity}:{expires}:{_mac(secret, audience, identity, expires)}"


def verify(secret: bytes, token: str, audience: str | list[str] | None) -> dict[str, Any]:
    """Return OIDC-shaped claims for a valid local task token, or raise ValueError."""
    if not token.startswith(PREFIX + ":"):
        raise ValueError("not a local task token")
    try:
        identity, expires_s, mac = token[len(PREFIX) + 1 :].split(":")
        expires = int(expires_s)
    except ValueError:
        raise ValueError("malformed local task token") from None

    now = int(time.time())
    if expires <= now or expires > now + MAX_TTL_SECONDS:
        raise ValueError("local task token expired or out of window")

    audiences = [audience] if isinstance(audience, str) else list(audience or [])
    for aud in audiences:
        if aud and hmac.compare_digest(mac, _mac(secret, aud, identity, expires)):
            return {"email": identity, "email_verified": True, "aud": aud, "exp": expires}
    raise ValueError("local task token audience mismatch")


class _IdTokenProxy:
    """Replaces google.oauth2.id_token inside utils.cloud_tasks only."""

    def __init__(self, real: Any, secret: bytes) -> None:
        self._real = real
        self._secret = secret

    def verify_oauth2_token(
        self,
        token: str,
        _request: Any = None,
        audience: Any = None,
        **_kwargs: Any,
    ) -> dict[str, Any]:
        return verify(self._secret, token, audience)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)


def install() -> bool:
    secret = load_secret()
    if secret is None:
        print("local_task_auth: no task secret configured; task routes remain closed", flush=True)
        return False
    import utils.cloud_tasks as cloud_tasks

    cloud_tasks.id_token = _IdTokenProxy(cloud_tasks.id_token, secret)
    return True
