from __future__ import annotations

import asyncio
import logging
import uuid
from typing import Any
from urllib.parse import quote

import httpx

from .config import VectorConfig
from .errors import ApiError

log = logging.getLogger("pinecone_qdrant")

_PAYLOAD_INDEX_FIELDS = ("_ns", "_pid", "md.uid")


def point_id(namespace: str, vector_id: str) -> str:
    """Derive a deterministic Qdrant UUID5 scoped by Pinecone namespace and vector ID."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"pinecone:{namespace}\x00{vector_id}"))


class QdrantStore:
    """Async REST client for Qdrant collection lifecycle and point operations."""

    def __init__(self, cfg: VectorConfig) -> None:
        self.cfg = cfg
        self._client = httpx.AsyncClient(
            base_url=cfg.qdrant_url,
            timeout=httpx.Timeout(cfg.qdrant_timeout_seconds),
        )
        self._ready: set[str] = set()
        self._ready_lock = asyncio.Lock()

    async def aclose(self) -> None:
        await self._client.aclose()

    async def request(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        *,
        missing_ok: bool = False,
    ) -> dict[str, Any]:
        try:
            resp = await self._client.request(method, path, json=body)
        except httpx.HTTPError as exc:
            raise ApiError(502, f"qdrant {method} {path}: {exc}") from exc

        if missing_ok and resp.status_code == 404:
            return {}
        if resp.status_code >= 400:
            status = 502 if resp.status_code >= 500 else 400
            raise ApiError(status, f"qdrant {method} {path}: {resp.status_code} {resp.text[:500]}")

        if not resp.content:
            return {}
        try:
            return resp.json()
        except ValueError:
            return {"text": resp.text}

    async def ensure_collection(self, name: str) -> str:
        """Create the Qdrant collection and required keyword payload indexes once; return URL-quoted name."""
        quoted = quote(name, safe="")
        if name in self._ready:
            return quoted
        async with self._ready_lock:
            if name in self._ready:
                return quoted
            info = await self.request("GET", f"/collections/{quoted}", missing_ok=True)
            if not info:
                await self.request(
                    "PUT",
                    f"/collections/{quoted}",
                    {
                        "vectors": {"size": self.cfg.embed_dims, "distance": "Cosine"},
                        "on_disk_payload": False,
                    },
                )
                log.info("created collection %s dim=%d", name, self.cfg.embed_dims)
            else:
                existing_size = (
                    ((info.get("result") or {}).get("config") or {})
                    .get("params", {})
                    .get("vectors", {})
                    .get("size")
                )
                if isinstance(existing_size, int) and existing_size != self.cfg.embed_dims:
                    log.warning(
                        "collection %s exists with dim=%d (configured EMBED_DIMS=%d)",
                        name,
                        existing_size,
                        self.cfg.embed_dims,
                    )
            for field in _PAYLOAD_INDEX_FIELDS:
                await self.request(
                    "PUT",
                    f"/collections/{quoted}/index?wait=true",
                    {"field_name": field, "field_schema": "keyword"},
                )
            self._ready.add(name)
        return quoted

    async def scroll_ids(self, collection_quoted: str, flt: dict[str, Any]) -> list[str]:
        ids: list[str] = []
        offset: Any = None
        while True:
            body: dict[str, Any] = {
                "filter": flt,
                "limit": self.cfg.scroll_page,
                "with_payload": ["_pid"],
                "with_vector": False,
            }
            if offset is not None:
                body["offset"] = offset
            res = (await self.request("POST", f"/collections/{collection_quoted}/points/scroll", body)).get("result") or {}
            ids.extend((p.get("payload") or {}).get("_pid", "") for p in res.get("points") or [])
            offset = res.get("next_page_offset")
            if offset is None:
                return ids
