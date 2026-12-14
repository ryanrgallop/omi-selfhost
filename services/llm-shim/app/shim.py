from __future__ import annotations

import copy
import json
import os
import re
import signal
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from app.config import Config
from app.files import FileError, FileStore

FILE_PATH_RE = re.compile(r"^/(?:v1/)?files/([^/]+)(/content)?/?$")
USER_AGENT = "omi-selfhost-llm-shim/0.2"
MAX_COMPAT_RETRIES = 3

PROPRIETARY_CHAT_KEYS = (
    "prompt_cache_options",
    "prompt_cache_key",
    "service_tier",
    "store",
    "google",
    "metadata",
)
PROPRIETARY_EMBED_KEYS = ("task_type", "title", "metadata")
OPTIONAL_EXTENSION_KEYS = (
    "reasoning_effort",
    "stream_options",
    "parallel_tool_calls",
    "seed",
    "user",
    "logit_bias",
    "logprobs",
    "top_logprobs",
)
REASONING_EFFORT_ALIASES = {
    "minimal": "low",
    "xhigh": "high",
    "max": "high",
}

_THINK_BLOCK_RE = re.compile(r"^\s*<think>.*?</think>\s*", re.DOTALL | re.IGNORECASE)
_CODE_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.DOTALL | re.IGNORECASE)

_tiktoken_lock = threading.Lock()
_cl100k_encoding: Any = None


def _decode_cl100k(token_ids: list[int]) -> str:
    global _cl100k_encoding
    with _tiktoken_lock:
        if _cl100k_encoding is None:
            import tiktoken

            _cl100k_encoding = tiktoken.get_encoding("cl100k_base")
    return _cl100k_encoding.decode(token_ids)


def _append_instruction_to_messages(messages: list[Any], instruction: str) -> list[Any]:
    updated = [dict(m) if isinstance(m, dict) else m for m in messages]
    for i in range(len(updated) - 1, -1, -1):
        msg = updated[i]
        if not isinstance(msg, dict) or msg.get("role") != "user":
            continue
        content = msg.get("content")
        if isinstance(content, str):
            msg["content"] = f"{content}\n\n{instruction}"
            return updated
        if isinstance(content, list):
            msg["content"] = [*content, {"type": "text", "text": instruction}]
            return updated
    updated.append({"role": "user", "content": instruction})
    return updated


def _schema_instruction(response_format: dict[str, Any]) -> str:
    if response_format.get("type") == "json_schema":
        js = response_format.get("json_schema") or {}
        schema = js.get("schema")
        if isinstance(schema, dict):
            compact = json.dumps(schema, separators=(",", ":"))
            return (
                "Return ONLY a single valid JSON value conforming strictly to this JSON Schema "
                f"(no markdown code fences or commentary):\n{compact}"
            )
    return "Return ONLY a single valid JSON object (no markdown code fences or commentary)."


def _strip_tool_strict(tools: Any) -> tuple[Any, bool]:
    if not isinstance(tools, list):
        return tools, False
    changed = False
    new_tools: list[Any] = []
    for item in tools:
        if isinstance(item, dict) and isinstance(item.get("function"), dict) and "strict" in item["function"]:
            fn = dict(item["function"])
            fn.pop("strict", None)
            new_tools.append({**item, "function": fn})
            changed = True
        else:
            new_tools.append(item)
    return new_tools, changed


def rewrite_chat_request(req: dict[str, Any], cfg: Config) -> tuple[dict[str, Any], list[str]]:
    fwd = dict(req)
    rules: list[str] = []
    if cfg.llm_model and fwd.get("model") != cfg.llm_model:
        rules.append(f"model:{fwd.get('model')}->{cfg.llm_model}")
        fwd["model"] = cfg.llm_model

    msgs = fwd.get("messages")
    if isinstance(msgs, list) and msgs:
        msgs = [dict(m) if isinstance(m, dict) else m for m in msgs]
        dev_converted = False
        bp_stripped = False
        text_flattened = False
        for msg in msgs:
            if not isinstance(msg, dict):
                continue
            role = msg.get("role")
            content = msg.get("content")
            if cfg.llm_strip_proprietary_params and isinstance(content, list):
                cleaned_parts: list[Any] = []
                for part in content:
                    if isinstance(part, dict) and "prompt_cache_breakpoint" in part:
                        p = dict(part)
                        p.pop("prompt_cache_breakpoint", None)
                        cleaned_parts.append(p)
                        bp_stripped = True
                    else:
                        cleaned_parts.append(part)
                if role in ("system", "developer", "tool") and cleaned_parts and all(
                    isinstance(p, dict) and p.get("type") == "text" and isinstance(p.get("text"), str)
                    for p in cleaned_parts
                ):
                    msg["content"] = "\n".join(p["text"] for p in cleaned_parts)
                    text_flattened = True
                elif bp_stripped:
                    msg["content"] = cleaned_parts
            if cfg.llm_normalize_developer_role and role == "developer":
                msg["role"] = "system"
                dev_converted = True

        if bp_stripped:
            rules.append("strip:prompt_cache_breakpoint")
        if text_flattened:
            rules.append("flatten:role_text_parts")
        if dev_converted:
            rules.append("developer_to_system")

        if not any(isinstance(m, dict) and m.get("role") == "user" for m in msgs):
            for i in range(len(msgs) - 1, -1, -1):
                if isinstance(msgs[i], dict) and msgs[i].get("role") in ("system", "developer"):
                    msgs[i] = {**msgs[i], "role": "user"}
                    rules.append("system_to_user")
                    break
        fwd["messages"] = msgs

    if cfg.llm_strip_proprietary_params:
        for key in PROPRIETARY_CHAT_KEYS:
            if key in fwd:
                fwd.pop(key)
                rules.append(f"drop:{key}")

    if cfg.llm_drop_max_tokens:
        for key in ("max_tokens", "max_completion_tokens"):
            if key in fwd:
                rules.append(f"drop:{key}={fwd.pop(key)}")

    if "stream_options" in fwd and (
        not fwd.get("stream")
        or fwd.get("stream_options") is None
        or cfg.llm_drop_stream_options
    ):
        fwd.pop("stream_options")
        rules.append("drop:stream_options")

    re_mode = cfg.llm_reasoning_effort
    if re_mode in ("drop", "off"):
        if "reasoning_effort" in fwd:
            rules.append(f"drop:reasoning_effort={fwd.pop('reasoning_effort')}")
    elif re_mode == "normalize":
        if "reasoning_effort" in fwd:
            val = fwd.get("reasoning_effort")
            if val is None or (isinstance(val, str) and not val.strip()):
                fwd.pop("reasoning_effort")
                rules.append("drop:reasoning_effort=empty")
            elif isinstance(val, str):
                low = val.strip().lower()
                mapped = REASONING_EFFORT_ALIASES.get(low)
                if mapped:
                    fwd["reasoning_effort"] = mapped
                    rules.append(f"reasoning_effort:{val}->{mapped}")
    elif re_mode != "passthrough":
        if fwd.get("reasoning_effort") != re_mode:
            rules.append(f"reasoning_effort:{fwd.get('reasoning_effort')}->{re_mode}")
            fwd["reasoning_effort"] = re_mode

    if "tools" in fwd and not fwd.get("tools"):
        fwd.pop("tools", None)
        rules.append("drop:empty_tools")
    if "tools" not in fwd:
        for key in ("tool_choice", "parallel_tool_calls"):
            if key in fwd:
                fwd.pop(key)
                rules.append(f"drop:{key}")
    elif "tool_choice" in fwd and fwd.get("tool_choice") is None:
        fwd.pop("tool_choice")
        rules.append("drop:tool_choice=null")

    resp_fmt = fwd.get("response_format")
    if isinstance(resp_fmt, dict):
        if cfg.llm_response_format_mode == "json_object" and resp_fmt.get("type") == "json_schema":
            fwd["messages"] = _append_instruction_to_messages(
                fwd.get("messages") or [], _schema_instruction(resp_fmt)
            )
            fwd["response_format"] = {"type": "json_object"}
            rules.append("downgrade:json_schema->json_object")
        elif cfg.llm_response_format_mode == "drop":
            fwd["messages"] = _append_instruction_to_messages(
                fwd.get("messages") or [], _schema_instruction(resp_fmt)
            )
            fwd.pop("response_format", None)
            rules.append(f"drop:response_format={resp_fmt.get('type')}")

    return fwd, rules


def downgrade_chat_request_on_error(
    fwd: dict[str, Any],
    err_body: bytes,
    cfg: Config,
    *,
    schema_injected: bool,
) -> tuple[dict[str, Any] | None, list[str], bool]:
    low = err_body.decode("utf-8", errors="replace").lower()
    nxt = copy.deepcopy(fwd)
    applied: list[str] = []

    if "reasoning" in low and "reasoning_effort" in nxt:
        nxt.pop("reasoning_effort", None)
        applied.append("retry_drop:reasoning_effort")

    if "stream_options" in low and "stream_options" in nxt:
        nxt.pop("stream_options", None)
        applied.append("retry_drop:stream_options")

    if "parallel_tool_calls" in low and "parallel_tool_calls" in nxt:
        nxt.pop("parallel_tool_calls", None)
        applied.append("retry_drop:parallel_tool_calls")

    if "tool_choice" in low and "tool_choice" in nxt:
        if nxt["tool_choice"] != "auto":
            nxt["tool_choice"] = "auto"
            applied.append("retry_downgrade:tool_choice->auto")
        else:
            nxt.pop("tool_choice", None)
            applied.append("retry_drop:tool_choice")

    if "max_completion_tokens" in low and "max_completion_tokens" in nxt:
        val = nxt.pop("max_completion_tokens")
        nxt.setdefault("max_tokens", val)
        applied.append("retry_rename:max_completion_tokens->max_tokens")

    if "strict" in low and "tools" in nxt:
        new_tools, changed = _strip_tool_strict(nxt.get("tools"))
        if changed:
            nxt["tools"] = new_tools
            applied.append("retry_drop:tools.strict")

    resp_fmt = nxt.get("response_format")
    if (
        isinstance(resp_fmt, dict)
        and cfg.llm_response_format_mode != "passthrough"
        and any(
            tok in low
            for tok in ("response_format", "json_schema", "strict", "schema", "grammar", "structured")
        )
    ):
        rtype = resp_fmt.get("type")
        if rtype == "json_schema":
            js = resp_fmt.get("json_schema")
            type_rejected = "strict" not in low and any(
                phrase in low
                for phrase in ("json_schema is not", "unsupported", "not supported", "invalid type", "json_object")
            )
            if isinstance(js, dict) and "strict" in js and not type_rejected:
                js.pop("strict", None)
                applied.append("retry_drop:response_format.strict")
            else:
                if not schema_injected:
                    nxt["messages"] = _append_instruction_to_messages(
                        nxt.get("messages") or [], _schema_instruction(resp_fmt)
                    )
                    schema_injected = True
                nxt["response_format"] = {"type": "json_object"}
                applied.append("retry_downgrade:json_schema->json_object")
        elif rtype == "json_object":
            if not schema_injected:
                nxt["messages"] = _append_instruction_to_messages(
                    nxt.get("messages") or [], _schema_instruction(resp_fmt)
                )
                schema_injected = True
            nxt.pop("response_format", None)
            applied.append("retry_drop:response_format")

    if not applied and any(
        tok in low
        for tok in (
            "extra_forbidden",
            "extra inputs are not permitted",
            "unknown field",
            "unrecognized",
            "unexpected keyword",
            "additional properties are not allowed",
        )
    ):
        for key in OPTIONAL_EXTENSION_KEYS:
            if key in nxt:
                nxt.pop(key, None)
                applied.append(f"retry_drop:{key}")
        new_tools, changed = _strip_tool_strict(nxt.get("tools"))
        if changed:
            nxt["tools"] = new_tools
            applied.append("retry_drop:tools.strict")

    if not applied:
        return None, [], schema_injected
    return nxt, applied, schema_injected


def _extract_json_payload(text: str) -> str | None:
    stripped = text.strip()
    if not stripped:
        return None
    try:
        json.loads(stripped)
        return None
    except ValueError:
        pass

    candidate = _THINK_BLOCK_RE.sub("", stripped).strip()
    if candidate and candidate != stripped:
        try:
            json.loads(candidate)
            return candidate
        except ValueError:
            pass

    for match in _CODE_FENCE_RE.finditer(candidate or stripped):
        inner = match.group(1).strip()
        if not inner:
            continue
        try:
            json.loads(inner)
            return inner
        except ValueError:
            continue
    return None


def _normalize_tool_calls(tool_calls: Any) -> bool:
    if not isinstance(tool_calls, list):
        return False
    changed = False
    for idx, tc in enumerate(tool_calls):
        if not isinstance(tc, dict):
            continue
        if not isinstance(tc.get("id"), str) or not tc["id"]:
            tc["id"] = f"call_{uuid.uuid4().hex[:24]}"
            changed = True
        if tc.get("type") != "function":
            tc["type"] = "function"
            changed = True
        fn = tc.get("function")
        if isinstance(fn, dict):
            args = fn.get("arguments")
            if args is None:
                fn["arguments"] = "{}"
                changed = True
            elif not isinstance(args, str):
                fn["arguments"] = json.dumps(args, separators=(",", ":"))
                changed = True
        if "index" in tc and not isinstance(tc["index"], int):
            tc["index"] = idx
            changed = True
    return changed


def normalize_chat_response(
    raw: bytes,
    fallback_model: str,
    *,
    expect_json: bool = False,
) -> tuple[bytes, dict[str, Any] | None]:
    try:
        body = json.loads(raw)
    except ValueError:
        return raw, None
    if not isinstance(body, dict):
        return raw, None

    changed = False
    if body.get("object") != "chat.completion":
        body["object"] = "chat.completion"
        changed = True
    if not isinstance(body.get("id"), str) or not body["id"]:
        body["id"] = f"chatcmpl-{uuid.uuid4().hex[:24]}"
        changed = True
    if not isinstance(body.get("model"), str) or not body["model"]:
        body["model"] = fallback_model or "local"
        changed = True
    if not isinstance(body.get("created"), int):
        body["created"] = int(time.time())
        changed = True

    choices = body.get("choices")
    if isinstance(choices, list):
        for choice in choices:
            if not isinstance(choice, dict):
                continue
            msg = choice.get("message")
            if not isinstance(msg, dict):
                continue
            if msg.get("role") != "assistant":
                msg["role"] = "assistant"
                changed = True
            if _normalize_tool_calls(msg.get("tool_calls")):
                changed = True
            if (
                expect_json
                and not msg.get("tool_calls")
                and isinstance(msg.get("content"), str)
            ):
                extracted = _extract_json_payload(msg["content"])
                if extracted is not None:
                    msg["content"] = extracted
                    changed = True

    if not changed:
        return raw, body
    return json.dumps(body, separators=(",", ":")).encode("utf-8"), body


def normalize_stream_sse_line(
    line: bytes,
    fallback_model: str,
    tool_ids: dict[int, str],
) -> bytes:
    stripped = line.strip()
    if not stripped.startswith(b"data:"):
        return line
    payload_bytes = stripped[5:].strip()
    if not payload_bytes or payload_bytes == b"[DONE]" or not payload_bytes.startswith(b"{"):
        return line
    if (
        b'"tool_calls"' not in payload_bytes
        and b'"object"' in payload_bytes
        and b'"id"' in payload_bytes
        and b'"model"' in payload_bytes
    ):
        return line
    try:
        chunk = json.loads(payload_bytes)
    except ValueError:
        return line
    if not isinstance(chunk, dict):
        return line

    changed = False
    if chunk.get("object") != "chat.completion.chunk":
        chunk["object"] = "chat.completion.chunk"
        changed = True
    if not isinstance(chunk.get("id"), str) or not chunk["id"]:
        chunk["id"] = f"chatcmpl-{uuid.uuid4().hex[:24]}"
        changed = True
    if not isinstance(chunk.get("model"), str) or not chunk["model"]:
        chunk["model"] = fallback_model or "local"
        changed = True

    choices = chunk.get("choices")
    if isinstance(choices, list):
        for choice in choices:
            if not isinstance(choice, dict):
                continue
            delta = choice.get("delta")
            if not isinstance(delta, dict):
                continue
            tcs = delta.get("tool_calls")
            if not isinstance(tcs, list):
                continue
            for pos, tc in enumerate(tcs):
                if not isinstance(tc, dict):
                    continue
                if not isinstance(tc.get("index"), int):
                    tc["index"] = pos
                    changed = True
                idx = tc["index"]
                if idx not in tool_ids:
                    if isinstance(tc.get("id"), str) and tc["id"]:
                        tool_ids[idx] = tc["id"]
                    else:
                        tc["id"] = f"call_{uuid.uuid4().hex[:24]}"
                        tool_ids[idx] = tc["id"]
                        changed = True
                    if tc.get("type") != "function":
                        tc["type"] = "function"
                        changed = True
                fn = tc.get("function")
                if isinstance(fn, dict):
                    args = fn.get("arguments")
                    if args is not None and not isinstance(args, str):
                        fn["arguments"] = json.dumps(args, separators=(",", ":"))
                        changed = True

    if not changed:
        return line
    eol = b"\r\n" if line.endswith(b"\r\n") else b"\n"
    return b"data: " + json.dumps(chunk, separators=(",", ":")).encode("utf-8") + eol


def rewrite_embeddings_request(
    req: dict[str, Any], cfg: Config
) -> tuple[dict[str, Any], list[str]]:
    fwd = dict(req)
    rules: list[str] = []
    if cfg.embed_model and fwd.get("model") != cfg.embed_model:
        rules.append(f"model:{fwd.get('model')}->{cfg.embed_model}")
        fwd["model"] = cfg.embed_model

    if cfg.llm_strip_proprietary_params:
        for key in PROPRIETARY_EMBED_KEYS:
            if key in fwd:
                fwd.pop(key)
                rules.append(f"drop:{key}")

    if cfg.embed_decode_tokens:
        inp = fwd.get("input")
        if isinstance(inp, list) and inp:
            if isinstance(inp[0], int):
                fwd["input"] = _decode_cl100k(inp)
                rules.append("decode_tokens:1")
            elif isinstance(inp[0], list) and all(
                isinstance(row, list) and (not row or isinstance(row[0], int)) for row in inp
            ):
                fwd["input"] = [_decode_cl100k(row) for row in inp]
                rules.append(f"decode_tokens:{len(inp)}")

    if (
        cfg.embed_forward_dimensions
        and cfg.embed_dims is not None
        and "dimensions" not in fwd
    ):
        fwd["dimensions"] = cfg.embed_dims
        rules.append(f"set:dimensions={cfg.embed_dims}")

    return fwd, rules


def downgrade_embeddings_request_on_error(
    fwd: dict[str, Any], err_body: bytes
) -> tuple[dict[str, Any] | None, list[str]]:
    low = err_body.decode("utf-8", errors="replace").lower()
    nxt = dict(fwd)
    applied: list[str] = []
    if "dimensions" in low and "dimensions" in nxt:
        nxt.pop("dimensions", None)
        applied.append("retry_drop:dimensions")
    if "encoding_format" in low and "encoding_format" in nxt:
        nxt.pop("encoding_format", None)
        applied.append("retry_drop:encoding_format")
    if not applied and any(
        tok in low for tok in ("extra_forbidden", "unknown field", "unrecognized", "unexpected keyword")
    ):
        for key in ("dimensions", "encoding_format", "user"):
            if key in nxt:
                nxt.pop(key, None)
                applied.append(f"retry_drop:{key}")
    if not applied:
        return None, []
    return nxt, applied


def normalize_embeddings_response(
    raw: bytes, fallback_model: str
) -> tuple[bytes, dict[str, Any] | None]:
    try:
        body = json.loads(raw)
    except ValueError:
        return raw, None
    if not isinstance(body, dict):
        return raw, None

    changed = False
    if body.get("object") != "list":
        body["object"] = "list"
        changed = True
    if not isinstance(body.get("model"), str) or not body["model"]:
        body["model"] = fallback_model or "local"
        changed = True
    if not changed:
        return raw, body
    return json.dumps(body, separators=(",", ":")).encode("utf-8"), body


class _Logger:
    def __init__(self, log_path: str):
        self._lock = threading.Lock()
        self._path = log_path
        if self._path:
            parent = os.path.dirname(self._path)
            if parent:
                os.makedirs(parent, exist_ok=True)

    def emit(self, record: dict[str, Any]) -> None:
        line = json.dumps(record, separators=(",", ":")) + "\n"
        with self._lock:
            sys.stdout.write(line)
            sys.stdout.flush()
            if self._path:
                with open(self._path, "a", encoding="utf-8") as fh:
                    fh.write(line)


class ShimServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, server_address: tuple[str, int], cfg: Config):
        self.cfg = cfg
        self.files = FileStore(
            root=cfg.files_dir,
            max_text_chars=cfg.files_max_text_chars,
            max_page_images=cfg.files_max_page_images,
        )
        self.logger = _Logger(cfg.log_path)
        super().__init__(server_address, ShimHandler)


class ShimHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: ShimServer

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _clean_path(self) -> str:
        return self.path.split("?", 1)[0].rstrip("/") or "/"

    def _read_body(self) -> bytes:
        te = (self.headers.get("Transfer-Encoding") or "").lower()
        if "chunked" in te:
            chunks: list[bytes] = []
            while True:
                line = self.rfile.readline()
                if not line:
                    break
                size = int(line.split(b";", 1)[0].strip(), 16)
                if size == 0:
                    while True:
                        trailer = self.rfile.readline()
                        if not trailer or trailer in (b"\r\n", b"\n"):
                            break
                    break
                chunks.append(self.rfile.read(size))
                self.rfile.read(2)
            return b"".join(chunks)
        length = int(self.headers.get("Content-Length", "0") or "0")
        return self.rfile.read(length) if length > 0 else b""

    def _send(self, status: int, body: bytes, ctype: str = "application/json") -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _upstream_headers(self, api_key: str) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "User-Agent": USER_AGENT,
        }
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        return headers

    def do_GET(self) -> None:
        path = self._clean_path()
        if path in ("/health", "/v1/health"):
            payload = {
                "ok": True,
                "llm_model": self.server.cfg.llm_model or None,
                "embed_model": self.server.cfg.embed_model or None,
            }
            return self._send(200, json.dumps(payload).encode("utf-8"))

        if path in ("/models", "/v1/models"):
            models: list[dict[str, Any]] = []
            seen: set[str] = set()
            for model_id in (self.server.cfg.llm_model, self.server.cfg.embed_model):
                if model_id and model_id not in seen:
                    seen.add(model_id)
                    models.append({"id": model_id, "object": "model"})
            return self._send(
                200, json.dumps({"object": "list", "data": models}).encode("utf-8")
            )

        if path in ("/files", "/v1/files"):
            data = self.server.files.list_files()
            return self._send(
                200, json.dumps({"object": "list", "data": data}).encode("utf-8")
            )

        match = FILE_PATH_RE.match(self.path.split("?", 1)[0])
        if match:
            return self._handle_files(match.group(1), match.group(2))

        self._refuse()

    def do_DELETE(self) -> None:
        match = FILE_PATH_RE.match(self.path.split("?", 1)[0])
        if match and not match.group(2):
            return self._handle_files(match.group(1), None)
        self._refuse()

    def do_POST(self) -> None:
        raw = self._read_body()
        path = self._clean_path()
        if path in ("/embeddings", "/v1/embeddings"):
            return self._handle_embeddings(raw)
        if path in ("/files", "/v1/files"):
            return self._handle_files(None, None, raw)
        if path in ("/chat/completions", "/v1/chat/completions"):
            return self._handle_chat(raw)
        self._refuse(raw)

    def _refuse(self, raw: bytes = b"") -> None:
        self.server.logger.emit(
            {
                "t": time.time(),
                "method": self.command,
                "path": self._clean_path(),
                "status": 501,
                "refused": True,
                "bytes": len(raw),
            }
        )
        body = json.dumps(
            {
                "error": {
                    "message": f"llm-shim: {self._clean_path()} is not implemented",
                    "type": "not_implemented",
                }
            }
        ).encode("utf-8")
        self._send(501, body)

    def _handle_files(
        self, file_id: str | None, sub: str | None, raw: bytes = b""
    ) -> None:
        rec: dict[str, Any] = {
            "t": time.time(),
            "method": self.command,
            "path": "/v1/files"
            + ("/<id>" if file_id else "")
            + ("/content" if sub else ""),
            "kind": "files",
        }
        try:
            if self.command == "POST":
                meta, doc = self.server.files.create(
                    self.headers.get("Content-Type", ""), raw
                )
                rec.update(
                    file_id=meta["id"], purpose=meta["purpose"], bytes=meta["bytes"]
                )
                if doc is not None:
                    rec.update(
                        doc_chars=doc["chars"],
                        truncated=doc["truncated"],
                        page_images=len(doc["pages_as_images"]),
                    )
                status, body, ctype = (
                    200,
                    json.dumps(meta).encode("utf-8"),
                    "application/json",
                )
            elif self.command == "DELETE":
                assert file_id is not None
                rec["file_id"] = file_id
                status, body, ctype = (
                    200,
                    json.dumps(self.server.files.delete(file_id)).encode("utf-8"),
                    "application/json",
                )
            elif sub:
                assert file_id is not None
                rec["file_id"] = file_id
                status, body, ctype = (
                    200,
                    self.server.files.content(file_id),
                    "application/octet-stream",
                )
            else:
                assert file_id is not None
                rec["file_id"] = file_id
                status, body, ctype = (
                    200,
                    json.dumps(self.server.files.retrieve(file_id)).encode("utf-8"),
                    "application/json",
                )
        except FileError as e:
            status, ctype = e.status, "application/json"
            body = json.dumps(
                {
                    "error": {
                        "message": e.message,
                        "type": e.kind,
                        "param": None,
                        "code": None,
                    }
                }
            ).encode("utf-8")
            rec["error"] = e.message[:200]

        rec["status"] = status
        self.server.logger.emit(rec)
        self._send(status, body, ctype)

    def _handle_embeddings(self, raw: bytes) -> None:
        cfg = self.server.cfg
        rec: dict[str, Any] = {
            "t": time.time(),
            "path": self._clean_path(),
            "kind": "embeddings",
            "bytes": len(raw),
        }
        t0 = time.time()
        try:
            req = json.loads(raw or b"{}")
            if not isinstance(req, dict):
                raise ValueError("JSON body must be an object")
        except ValueError:
            return self._send(
                400,
                b'{"error":{"message":"invalid JSON","type":"invalid_request_error"}}',
            )

        rec["asked_model"] = req.get("model")
        fwd, rules = rewrite_embeddings_request(req, cfg)
        rec["rules"] = rules
        inp = fwd.get("input")
        rec["n_inputs"] = len(inp) if isinstance(inp, list) else 1

        status = 502
        for attempt in range(MAX_COMPAT_RETRIES + 1):
            up_req = urllib.request.Request(
                f"{cfg.embed_base_url}/embeddings",
                json.dumps(fwd).encode("utf-8"),
                self._upstream_headers(cfg.embed_api_key),
            )
            try:
                with urllib.request.urlopen(up_req, timeout=cfg.llm_timeout_seconds) as up:
                    status = up.status
                    ctype = up.headers.get("Content-Type", "application/json")
                    out = up.read()
                out, body = normalize_embeddings_response(out, str(fwd.get("model") or ""))
                self._send(status, out, ctype)
                if isinstance(body, dict):
                    try:
                        rec["usage"] = body.get("usage")
                        emb = (body.get("data") or [{}])[0].get("embedding")
                        rec["dims"] = len(emb) if isinstance(emb, list) else None
                    except (AttributeError, IndexError):
                        pass
                break
            except urllib.error.HTTPError as e:
                status = e.code
                ctype = e.headers.get("Content-Type", "application/json")
                out = e.read()
                if cfg.llm_compat_retry and status in (400, 422) and attempt < MAX_COMPAT_RETRIES:
                    nxt, retry_rules = downgrade_embeddings_request_on_error(fwd, out)
                    if nxt is not None:
                        fwd = nxt
                        rules.extend(retry_rules)
                        continue
                self._send(status, out, ctype)
                rec["error"] = out[:300].decode("utf-8", errors="replace")
                break
            except (BrokenPipeError, ConnectionResetError) as e:
                status = 499
                rec["error"] = repr(e)[:300]
                break
            except (urllib.error.URLError, TimeoutError, OSError) as e:
                status = 502
                rec["error"] = repr(e)[:300]
                try:
                    self._send(
                        502,
                        json.dumps(
                            {
                                "error": {
                                    "message": "upstream embeddings endpoint unreachable",
                                    "type": "upstream",
                                }
                            }
                        ).encode("utf-8"),
                    )
                except OSError:
                    pass
                break

        rec["status"] = status
        rec["latency_s"] = round(time.time() - t0, 3)
        self.server.logger.emit(rec)

    def _handle_chat(self, raw: bytes) -> None:
        cfg = self.server.cfg
        try:
            req = json.loads(raw or b"{}")
            if not isinstance(req, dict):
                raise ValueError("JSON body must be an object")
        except ValueError:
            return self._send(
                400,
                b'{"error":{"message":"invalid JSON","type":"invalid_request_error"}}',
            )

        orig_resp_fmt = req.get("response_format")
        expect_json = isinstance(orig_resp_fmt, dict) and orig_resp_fmt.get("type") in (
            "json_schema",
            "json_object",
        )
        fwd, rules = rewrite_chat_request(req, cfg)
        schema_injected = any(
            r.startswith(("downgrade:json_schema->", "drop:response_format=")) for r in rules
        )
        try:
            n_files = self.server.files.inline_file_parts(fwd.get("messages"))
        except FileError as e:
            self.server.logger.emit(
                {
                    "t": time.time(),
                    "path": self._clean_path(),
                    "asked_model": req.get("model"),
                    "kind": "files",
                    "status": e.status,
                    "error": e.message[:200],
                }
            )
            return self._send(
                e.status,
                json.dumps(
                    {"error": {"message": e.message, "type": e.kind}}
                ).encode("utf-8"),
            )

        if n_files:
            rules.append(f"inline_files:{n_files}")

        rec: dict[str, Any] = {
            "t": time.time(),
            "path": self._clean_path(),
            "kind": "chat",
            "asked_model": req.get("model"),
            "stream": bool(fwd.get("stream")),
            "tools": len(fwd.get("tools") or []),
            "response_format": (orig_resp_fmt or {}).get("type")
            if isinstance(orig_resp_fmt, dict)
            else None,
            "n_messages": len(fwd.get("messages") or []),
            "rules": rules,
        }
        self._forward_chat(fwd, rec, expect_json=expect_json, schema_injected=schema_injected)
        self.server.logger.emit(rec)

    def _forward_chat(
        self,
        fwd: dict[str, Any],
        rec: dict[str, Any],
        *,
        expect_json: bool = False,
        schema_injected: bool = False,
    ) -> None:
        cfg = self.server.cfg
        t0 = time.time()
        status = 502
        headers_sent = False
        fallback_model = str(fwd.get("model") or cfg.llm_model or "local")

        for attempt in range(MAX_COMPAT_RETRIES + 1):
            up_req = urllib.request.Request(
                f"{cfg.llm_base_url}/chat/completions",
                json.dumps(fwd).encode("utf-8"),
                self._upstream_headers(cfg.llm_api_key),
            )
            try:
                with urllib.request.urlopen(up_req, timeout=cfg.llm_timeout_seconds) as up:
                    status = up.status
                    ctype = up.headers.get("Content-Type", "application/json")
                    if fwd.get("stream"):
                        self.send_response(status)
                        self.send_header("Content-Type", ctype)
                        self.send_header("Transfer-Encoding", "chunked")
                        self.end_headers()
                        headers_sent = True
                        chunks: list[bytes] = []
                        tool_ids: dict[int, str] = {}
                        while True:
                            line = up.readline()
                            if not line:
                                break
                            norm_line = normalize_stream_sse_line(line, fallback_model, tool_ids)
                            chunks.append(norm_line)
                            self.wfile.write(b"%x\r\n%s\r\n" % (len(norm_line), norm_line))
                            self.wfile.flush()
                        self.wfile.write(b"0\r\n\r\n")
                        self.wfile.flush()
                        out = b"".join(chunks)
                        for ln in reversed(out.splitlines()):
                            s_ln = ln.strip()
                            if s_ln.startswith(b"data:") and b'"usage"' in s_ln:
                                payload = s_ln[5:].strip()
                                if payload.startswith(b"{"):
                                    try:
                                        rec["usage"] = json.loads(payload).get("usage")
                                    except ValueError:
                                        pass
                                    break
                    else:
                        out = up.read()
                        out, body = normalize_chat_response(
                            out, fallback_model, expect_json=expect_json
                        )
                        self._send(status, out, ctype)
                        headers_sent = True
                        if isinstance(body, dict):
                            try:
                                rec["usage"] = body.get("usage")
                                choice = (body.get("choices") or [{}])[0]
                                rec["finish"] = choice.get("finish_reason")
                                msg = choice.get("message") or {}
                                rec["content_chars"] = len(msg.get("content") or "")
                                rec["tool_calls"] = len(msg.get("tool_calls") or [])
                            except (AttributeError, IndexError):
                                pass
                break
            except urllib.error.HTTPError as e:
                out = e.read()
                status = e.code
                ctype = e.headers.get("Content-Type", "application/json")
                if (
                    not headers_sent
                    and cfg.llm_compat_retry
                    and status in (400, 422)
                    and attempt < MAX_COMPAT_RETRIES
                ):
                    nxt, retry_rules, schema_injected = downgrade_chat_request_on_error(
                        fwd, out, cfg, schema_injected=schema_injected
                    )
                    if nxt is not None:
                        fwd = nxt
                        rec["rules"].extend(retry_rules)
                        continue
                self._send(status, out, ctype)
                rec["error"] = out[:300].decode("utf-8", errors="replace")
                break
            except (BrokenPipeError, ConnectionResetError) as e:
                status = 499
                rec["error"] = repr(e)[:300]
                if headers_sent:
                    self.close_connection = True
                break
            except (urllib.error.URLError, TimeoutError, OSError) as e:
                status = 502
                rec["error"] = repr(e)[:300]
                if headers_sent:
                    self.close_connection = True
                else:
                    try:
                        self._send(
                            502,
                            json.dumps(
                                {
                                    "error": {
                                        "message": "upstream LLM endpoint unreachable",
                                        "type": "upstream",
                                    }
                                }
                            ).encode("utf-8"),
                        )
                    except OSError:
                        pass
                break

        rec["status"] = status
        rec["latency_s"] = round(time.time() - t0, 3)


def create_server(cfg: Config) -> ShimServer:
    return ShimServer((cfg.host, cfg.port), cfg)


def main() -> None:
    cfg = Config.from_env()
    server = create_server(cfg)

    def _handle_signal(_signum: int, _frame: Any) -> None:
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    sys.stdout.write(
        json.dumps(
            {
                "event": "startup",
                "host": cfg.host,
                "port": cfg.port,
                "llm_base_url": cfg.llm_base_url,
                "llm_model": cfg.llm_model or None,
                "embed_base_url": cfg.embed_base_url,
                "embed_model": cfg.embed_model or None,
                "files_dir": str(cfg.files_dir),
            },
            separators=(",", ":"),
        )
        + "\n"
    )
    sys.stdout.flush()
    try:
        server.serve_forever()
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
