from __future__ import annotations

import os
from dataclasses import dataclass


def _int_env(*names: str, default: int) -> int:
    for name in names:
        raw = os.getenv(name)
        if raw is not None and raw.strip() != "":
            val = int(raw.strip())
            if val <= 0:
                raise ValueError(f"{name} must be positive, got {val}")
            return val
    return default


def _float_env(*names: str, default: float) -> float:
    for name in names:
        raw = os.getenv(name)
        if raw is not None and raw.strip() != "":
            val = float(raw.strip())
            if val <= 0:
                raise ValueError(f"{name} must be positive, got {val}")
            return val
    return default


def _str_env(*names: str, default: str = "") -> str:
    for name in names:
        raw = os.getenv(name)
        if raw is not None and raw.strip() != "":
            return raw.strip()
    return default


@dataclass(frozen=True)
class VectorConfig:
    """Runtime configuration for the Pinecone-over-Qdrant REST shim."""

    host: str
    port: int
    qdrant_url: str
    embed_dims: int
    index_name: str
    public_url: str
    qdrant_timeout_seconds: float
    scroll_page: int

    @classmethod
    def from_env(cls) -> "VectorConfig":
        return cls(
            host=_str_env("PINECONE_HOST", "OMI_VECTOR_HOST", default="0.0.0.0"),
            port=_int_env("PINECONE_PORT", "OMI_VECTOR_PORT", default=8090),
            qdrant_url=_str_env("QDRANT_URL", default="http://qdrant:6333").rstrip("/"),
            embed_dims=_int_env("EMBED_DIMS", "OMI_VECTOR_DIMENSION", default=768),
            index_name=_str_env("PINECONE_INDEX_NAME", "OMI_VECTOR_INDEX", default="omi-local"),
            public_url=_str_env("PINECONE_PUBLIC_URL", "OMI_VECTOR_PUBLIC_URL", default="").rstrip("/"),
            qdrant_timeout_seconds=_float_env("QDRANT_TIMEOUT_SECONDS", default=60.0),
            scroll_page=_int_env("QDRANT_SCROLL_PAGE", default=1000),
        )
