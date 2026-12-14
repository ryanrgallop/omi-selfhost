from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def _bool_env(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() not in {"0", "false", "no", "off"}


def _int_env(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return int(raw.strip())


def _opt_int_env(name: str) -> int | None:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return None
    return int(raw.strip())


def _float_env(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return float(raw.strip())


def _normalize_base_url(raw: str, trailing_endpoint: str) -> str:
    url = raw.strip().rstrip("/")
    if url.endswith(trailing_endpoint):
        url = url[: -len(trailing_endpoint)].rstrip("/")
    return url


@dataclass(frozen=True)
class Config:
    host: str
    port: int
    llm_base_url: str
    llm_api_key: str
    llm_model: str
    llm_timeout_seconds: float
    llm_drop_max_tokens: bool
    llm_drop_stream_options: bool
    llm_reasoning_effort: str
    llm_response_format_mode: str
    llm_normalize_developer_role: bool
    llm_strip_proprietary_params: bool
    llm_compat_retry: bool
    embed_base_url: str
    embed_api_key: str
    embed_model: str
    embed_dims: int | None
    embed_forward_dimensions: bool
    embed_decode_tokens: bool
    files_dir: Path
    files_max_text_chars: int
    files_max_page_images: int
    log_path: str

    @classmethod
    def from_env(cls) -> Config:
        llm_base_url = _normalize_base_url(
            os.environ.get("LLM_BASE_URL", "http://host.docker.internal:11434/v1"),
            "/chat/completions",
        )
        llm_api_key = os.environ.get("LLM_API_KEY", "")
        embed_base_raw = os.environ.get("EMBED_BASE_URL")
        embed_base_url = (
            _normalize_base_url(embed_base_raw, "/embeddings")
            if embed_base_raw and embed_base_raw.strip()
            else llm_base_url
        )
        if "EMBED_API_KEY" in os.environ:
            embed_api_key = os.environ["EMBED_API_KEY"]
        else:
            embed_api_key = llm_api_key

        reasoning_effort = os.environ.get("LLM_REASONING_EFFORT", "normalize").strip().lower() or "normalize"
        response_format_mode = os.environ.get("LLM_RESPONSE_FORMAT_MODE", "auto").strip().lower() or "auto"
        if response_format_mode not in {"auto", "passthrough", "json_object", "drop"}:
            response_format_mode = "auto"

        files_dir_raw = os.environ.get("SHIM_FILES_DIR", "/data/files")
        return cls(
            host=os.environ.get("SHIM_HOST", "0.0.0.0"),
            port=_int_env("SHIM_PORT", _int_env("PORT", 8085)),
            llm_base_url=llm_base_url,
            llm_api_key=llm_api_key,
            llm_model=os.environ.get("LLM_MODEL", "").strip(),
            llm_timeout_seconds=_float_env("LLM_TIMEOUT_SECONDS", 300.0),
            llm_drop_max_tokens=_bool_env("LLM_DROP_MAX_TOKENS", True),
            llm_drop_stream_options=_bool_env("LLM_DROP_STREAM_OPTIONS", False),
            llm_reasoning_effort=reasoning_effort,
            llm_response_format_mode=response_format_mode,
            llm_normalize_developer_role=_bool_env("LLM_NORMALIZE_DEVELOPER_ROLE", True),
            llm_strip_proprietary_params=_bool_env("LLM_STRIP_PROPRIETARY_PARAMS", True),
            llm_compat_retry=_bool_env("LLM_COMPAT_RETRY", True),
            embed_base_url=embed_base_url,
            embed_api_key=embed_api_key,
            embed_model=os.environ.get("EMBED_MODEL", "").strip(),
            embed_dims=_opt_int_env("EMBED_DIMS"),
            embed_forward_dimensions=_bool_env("EMBED_FORWARD_DIMENSIONS", False),
            embed_decode_tokens=_bool_env("EMBED_DECODE_TOKENS", True),
            files_dir=Path(os.path.expanduser(files_dir_raw)),
            files_max_text_chars=_int_env("SHIM_FILES_MAX_TEXT_CHARS", 200000),
            files_max_page_images=_int_env("SHIM_FILES_MAX_PAGE_IMAGES", 20),
            log_path=os.environ.get("SHIM_LOG_PATH", "").strip(),
        )
