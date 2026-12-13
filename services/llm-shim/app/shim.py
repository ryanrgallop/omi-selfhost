from __future__ import annotations

import json
import os
import re
import signal
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from app.config import Config
from app.files import FileError, FileStore

FILE_PATH_RE = re.compile(r"^/(?:v1/)?files/([^/]+)(/content)?/?$")
USER_AGENT = "omi-selfhost-llm-shim/0.1"

_tiktoken_lock = threading.Lock()
_cl100k_encoding: Any = None


def _decode_cl100k(token_ids: list[int]) -> str:
    global _cl100k_encoding
    with _tiktoken_lock:
        if _cl100k_encoding is None:
            import tiktoken

            _cl100k_encoding = tiktoken.get_encoding("cl100k_base")
    return _cl100k_encoding.decode(token_ids)


def rewrite_chat_request(req: dict[str, Any], cfg: Config) -> tuple[dict[str, Any], list[str]]:
    fwd = dict(req)
    rules: list[str] = []
    if cfg.llm_model and fwd.get("model") != cfg.llm_model:
        rules.append(f"model:{fwd.get('model')}->{cfg.llm_model}")
        fwd["model"] = cfg.llm_model

    msgs = fwd.get("messages")
    if (
        isinstance(msgs, list)
        and msgs
        and not any(isinstance(m, dict) and m.get("role") == "user" for m in msgs)
    ):
        for i in range(len(msgs) - 1, -1, -1):
            if isinstance(msgs[i], dict) and msgs[i].get("role") in ("system", "developer"):
                msgs = list(msgs)
                msgs[i] = {**msgs[i], "role": "user"}
                fwd["messages"] = msgs
                rules.append("system_to_user")
                break

    if cfg.llm_drop_max_tokens:
        for key in ("max_tokens", "max_completion_tokens"):
            if key in fwd:
                rules.append(f"drop:{key}={fwd.pop(key)}")

    if not fwd.get("stream") and "stream_options" in fwd:
        fwd.pop("stream_options")
        rules.append("drop:stream_options")

    return fwd, rules


def rewrite_embeddings_request(
    req: dict[str, Any], cfg: Config
) -> tuple[dict[str, Any], list[str]]:
    fwd = dict(req)
    rules: list[str] = []
    if cfg.embed_model and fwd.get("model") != cfg.embed_model:
        rules.append(f"model:{fwd.get('model')}->{cfg.embed_model}")
        fwd["model"] = cfg.embed_model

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
            self._send(status, out, ctype)
            try:
                body = json.loads(out)
                rec["usage"] = body.get("usage")
                emb = (body.get("data") or [{}])[0].get("embedding")
                rec["dims"] = len(emb) if isinstance(emb, list) else None
            except (ValueError, AttributeError, IndexError):
                pass
        except urllib.error.HTTPError as e:
            status = e.code
            ctype = e.headers.get("Content-Type", "application/json")
            out = e.read()
            self._send(status, out, ctype)
            rec["error"] = out[:300].decode("utf-8", errors="replace")
        except (BrokenPipeError, ConnectionResetError) as e:
            status = 499
            rec["error"] = repr(e)[:300]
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

        fwd, rules = rewrite_chat_request(req, cfg)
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
            "response_format": (fwd.get("response_format") or {}).get("type")
            if isinstance(fwd.get("response_format"), dict)
            else None,
            "n_messages": len(fwd.get("messages") or []),
            "rules": rules,
        }
        self._forward_chat(fwd, rec)
        self.server.logger.emit(rec)

    def _forward_chat(self, fwd: dict[str, Any], rec: dict[str, Any]) -> None:
        cfg = self.server.cfg
        t0 = time.time()
        up_req = urllib.request.Request(
            f"{cfg.llm_base_url}/chat/completions",
            json.dumps(fwd).encode("utf-8"),
            self._upstream_headers(cfg.llm_api_key),
        )
        headers_sent = False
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
                    while True:
                        line = up.readline()
                        if not line:
                            break
                        chunks.append(line)
                        self.wfile.write(b"%x\r\n%s\r\n" % (len(line), line))
                        self.wfile.flush()
                    self.wfile.write(b"0\r\n\r\n")
                    self.wfile.flush()
                    out = b"".join(chunks)
                    for ln in reversed(out.splitlines()):
                        if ln.startswith(b"data: {") and b'"usage"' in ln:
                            try:
                                rec["usage"] = json.loads(ln[6:]).get("usage")
                            except ValueError:
                                pass
                            break
                else:
                    out = up.read()
                    self._send(status, out, ctype)
                    headers_sent = True
                    try:
                        body = json.loads(out)
                        rec["usage"] = body.get("usage")
                        choice = (body.get("choices") or [{}])[0]
                        rec["finish"] = choice.get("finish_reason")
                        msg = choice.get("message") or {}
                        rec["content_chars"] = len(msg.get("content") or "")
                        rec["tool_calls"] = len(msg.get("tool_calls") or [])
                    except (ValueError, AttributeError, IndexError):
                        pass
        except urllib.error.HTTPError as e:
            out = e.read()
            status = e.code
            ctype = e.headers.get("Content-Type", "application/json")
            self._send(status, out, ctype)
            rec["error"] = out[:300].decode("utf-8", errors="replace")
        except (BrokenPipeError, ConnectionResetError) as e:
            status = 499
            rec["error"] = repr(e)[:300]
            if headers_sent:
                self.close_connection = True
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
