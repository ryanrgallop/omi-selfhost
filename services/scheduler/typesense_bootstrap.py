from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any

logger = logging.getLogger("omi_selfhost.bootstrap")

DEFAULT_SCHEMA_FILE = Path("/app/typesense/conversations.schema")
# Upstream conversations.schema declares geolocation as "object" and structured.category as required;
# Typesense 27.1 rejects [lat, lng] geopoint arrays and v3 summaries without category unless adjusted.
TYPESENSE_FIELD_OVERRIDES: dict[str, dict[str, Any]] = {
    "geolocation": {"type": "geopoint"},
    "structured.category": {"optional": True},
}

READ_GATE_PATH = "memory_control/global_read_gate"
READ_GATE_DOC: dict[str, Any] = {
    "route_scope": "get_v3_memories",
    "purpose": "memory_v3_runtime_enablement",
    "owner": "omi_selfhost",
    "config_schema_version": 1,
    "memory_reads_enabled": True,
    "kill_switch_active": False,
}


def load_conversations_schema(schema_path: Path | None = None) -> dict[str, Any]:
    path = schema_path or Path(os.getenv("TYPESENSE_SCHEMA_FILE", str(DEFAULT_SCHEMA_FILE)))
    schema = json.loads(path.read_text(encoding="utf-8"))
    for field in schema.get("fields", []):
        override = TYPESENSE_FIELD_OVERRIDES.get(field.get("name", ""))
        if override:
            field.update(override)
    return schema


def ensure_typesense_conversations(schema_path: Path | None = None) -> str:
    if not (os.getenv("TYPESENSE_HOST") and os.getenv("TYPESENSE_API_KEY")):
        return "unconfigured"
    try:
        from typesense.exceptions import ObjectNotFound
        from utils.conversations.search import client

        schema = load_conversations_schema(schema_path)
        try:
            client.collections[schema["name"]].retrieve()
            return "exists"
        except ObjectNotFound:
            client.collections.create(schema)
            return "created"
    except Exception as exc:
        logger.warning("event=typesense_bootstrap outcome=error error=%s: %s", type(exc).__name__, exc)
        return f"error: {type(exc).__name__}: {exc}"


def ensure_memory_read_gate() -> str:
    try:
        from database._client import get_firestore_client

        ref = get_firestore_client().document(READ_GATE_PATH)
        if ref.get().exists:
            return "exists"
        ref.create(READ_GATE_DOC)
        return "created"
    except Exception as exc:
        logger.warning("event=memory_read_gate_bootstrap outcome=error error=%s: %s", type(exc).__name__, exc)
        return f"error: {type(exc).__name__}: {exc}"


def ensure_all() -> dict[str, str]:
    return {
        "typesense": ensure_typesense_conversations(),
        "memory_read_gate": ensure_memory_read_gate(),
    }
