from __future__ import annotations

import hashlib
import json
import math
import os
import signal
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any


def _deterministic_vector(text: str, dims: int = 8) -> list[float]:
    digest = hashlib.sha256(text.encode("utf-8")).digest()
    raw = [((digest[i % len(digest)] / 255.0) * 2.0) - 1.0 for i in range(dims)]
    norm = math.sqrt(sum(v * v for v in raw)) or 1.0
    return [round(v / norm, 6) for v in raw]


def _extract_texts_and_images(messages: list[dict[str, Any]]) -> tuple[list[str], list[str]]:
    texts: list[str] = []
    images: list[str] = []
    for msg in messages:
        content = msg.get("content")
        if isinstance(content, str):
            texts.append(content)
        elif isinstance(content, list):
            for part in content:
                if not isinstance(part, dict):
                    continue
                if part.get("type") == "text" and isinstance(part.get("text"), str):
                    texts.append(part["text"])
                elif part.get("type") == "image_url":
                    url = (part.get("image_url") or {}).get("url")
                    if isinstance(url, str):
                        images.append(url)
    return texts, images


class MockOpenAIServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, server_address: tuple[str, int]):
        self.lock = threading.Lock()
        self.recorded: list[dict[str, Any]] = []
        super().__init__(server_address, MockOpenAIHandler)


class MockOpenAIHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: MockOpenAIServer

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send_json(self, status: int, payload: Any) -> None:
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or "0")
        raw = self.rfile.read(length) if length > 0 else b"{}"
        return json.loads(raw)

    def do_GET(self) -> None:
        path = self.path.split("?", 1)[0].rstrip("/") or "/"
        if path in ("/health", "/v1/health"):
            return self._send_json(200, {"ok": True})
        if path == "/_recorded":
            with self.server.lock:
                return self._send_json(200, list(self.server.recorded))
        self._send_json(404, {"error": {"message": f"not found: {path}"}})

    def do_POST(self) -> None:
        path = self.path.split("?", 1)[0].rstrip("/") or "/"
        if path == "/_reset":
            with self.server.lock:
                self.server.recorded.clear()
            return self._send_json(200, {"ok": True})

        body = self._read_json()
        with self.server.lock:
            self.server.recorded.append(
                {
                    "method": "POST",
                    "path": path,
                    "authorization": self.headers.get("Authorization"),
                    "user_agent": self.headers.get("User-Agent"),
                    "body": body,
                }
            )

        if path == "/v1/embeddings":
            return self._handle_embeddings(body)
        if path == "/v1/chat/completions":
            return self._handle_chat(body)
        self._send_json(404, {"error": {"message": f"not found: {path}"}})

    def _handle_embeddings(self, body: dict[str, Any]) -> None:
        inp = body.get("input")
        if isinstance(inp, str):
            texts = [inp]
        elif isinstance(inp, list) and all(isinstance(x, str) for x in inp):
            texts = inp
        else:
            return self._send_json(
                400,
                {
                    "error": {
                        "message": "mock-openai embeddings requires string or list[str] input",
                        "type": "invalid_request_error",
                    }
                },
            )
        joined = " ".join(texts)
        if "REJECT_EMBED_DIMS" in joined and "dimensions" in body:
            return self._send_json(
                400,
                {"error": {"message": "unsupported parameter: dimensions", "type": "invalid_request_error"}},
            )
        if "REJECT_EMBED_ENCODING" in joined and "encoding_format" in body:
            return self._send_json(
                422,
                {"error": {"message": "encoding_format is not supported", "type": "invalid_request_error"}},
            )
        dims = int(body.get("dimensions") or 8)
        data = [
            {"object": "embedding", "index": idx, "embedding": _deterministic_vector(t, dims)}
            for idx, t in enumerate(texts)
        ]
        self._send_json(
            200,
            {
                "object": "list",
                "data": data,
                "model": body.get("model", "mock-embed"),
                "usage": {"prompt_tokens": sum(len(t.split()) for t in texts), "total_tokens": sum(len(t.split()) for t in texts)},
            },
        )

    def _handle_chat(self, body: dict[str, Any]) -> None:
        messages = body.get("messages") or []
        texts, images = _extract_texts_and_images(messages)
        joined = "\n".join(texts)

        if "TRIGGER_ERROR_429" in joined:
            return self._send_json(
                429,
                {"error": {"message": "upstream rate limit", "type": "rate_limit_error"}},
            )

        if "TRIGGER_CONTEXT_LENGTH_400" in joined:
            return self._send_json(
                400,
                {"error": {"message": "maximum context length exceeded", "type": "invalid_request_error"}},
            )

        if "REJECT_REASONING_EFFORT" in joined and "reasoning_effort" in body:
            return self._send_json(
                400,
                {"error": {"message": "unsupported parameter: reasoning_effort", "type": "invalid_request_error"}},
            )

        if "REJECT_STREAM_OPTIONS" in joined and "stream_options" in body:
            return self._send_json(
                400,
                {"error": {"message": "stream_options is not supported by this provider", "type": "invalid_request_error"}},
            )

        if "REJECT_STRICT_ONLY" in joined:
            rf = body.get("response_format") or {}
            if isinstance(rf, dict) and isinstance(rf.get("json_schema"), dict) and "strict" in rf["json_schema"]:
                return self._send_json(
                    422,
                    {"error": {"message": "json_schema strict mode is unsupported", "type": "invalid_request_error"}},
                )

        if "REJECT_JSON_SCHEMA" in joined:
            rf = body.get("response_format") or {}
            if isinstance(rf, dict) and rf.get("type") == "json_schema":
                return self._send_json(
                    400,
                    {"error": {"message": "response_format json_schema is not supported", "type": "invalid_request_error"}},
                )

        if "REJECT_ALL_RESPONSE_FORMAT" in joined and "response_format" in body:
            return self._send_json(
                400,
                {"error": {"message": "response_format is not supported", "type": "invalid_request_error"}},
            )

        if "REJECT_TOOL_COMPAT" in joined:
            if "parallel_tool_calls" in body:
                return self._send_json(
                    400,
                    {"error": {"message": "parallel_tool_calls is not supported", "type": "invalid_request_error"}},
                )
            if any(isinstance(t, dict) and "strict" in (t.get("function") or {}) for t in (body.get("tools") or [])):
                return self._send_json(
                    400,
                    {"error": {"message": "tools function strict is not supported", "type": "invalid_request_error"}},
                )
            if body.get("tool_choice") not in (None, "auto"):
                return self._send_json(
                    400,
                    {"error": {"message": "named tool_choice is not supported", "type": "invalid_request_error"}},
                )

        created = int(time.time())
        model = body.get("model", "mock-chat")

        if "RETURN_OLLAMA_TOOL_CALL" in joined:
            if body.get("stream"):
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.end_headers()
                self.close_connection = True
                chunk = {
                    "choices": [
                        {
                            "index": 0,
                            "delta": {
                                "role": "assistant",
                                "tool_calls": [
                                    {"function": {"name": "lookup_weather", "arguments": {"city": "Seattle"}}}
                                ],
                            },
                            "finish_reason": "tool_calls",
                        }
                    ]
                }
                self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode("utf-8"))
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()
                return
            return self._send_json(
                200,
                {
                    "choices": [
                        {
                            "index": 0,
                            "message": {
                                "content": None,
                                "tool_calls": [
                                    {"function": {"name": "lookup_weather", "arguments": {"city": "Seattle"}}}
                                ],
                            },
                            "finish_reason": "tool_calls",
                        }
                    ]
                },
            )

        if "RETURN_FENCED_THINK_JSON" in joined:
            return self._send_json(
                200,
                {
                    "id": "",
                    "choices": [
                        {
                            "index": 0,
                            "message": {
                                "content": '<think>deciding fields</think>\n```json\n{"status":"ok","count":3}\n```',
                            },
                            "finish_reason": "stop",
                        }
                    ],
                },
            )

        attachments = [t for t in texts if "<attachment " in t]
        if attachments or images:
            answer_parts = []
            if attachments:
                answer_parts.append("ATTACHMENT_CONTENT: " + " || ".join(attachments))
            if images:
                answer_parts.append(f"IMAGE_COUNT={len(images)}")
            answer = " ".join(answer_parts)
        else:
            answer = f"ECHO[{body.get('model')}]: {texts[-1] if texts else ''}"

        if body.get("stream"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True

            midpoint = max(1, len(answer) // 2)
            pieces = [answer[:midpoint], answer[midpoint:]]
            for piece in pieces:
                if not piece:
                    continue
                chunk = {
                    "id": "chatcmpl-mock-stream",
                    "object": "chat.completion.chunk",
                    "created": created,
                    "model": model,
                    "choices": [{"index": 0, "delta": {"role": "assistant", "content": piece}, "finish_reason": None}],
                }
                self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode("utf-8"))
                self.wfile.flush()

            final_chunk = {
                "id": "chatcmpl-mock-stream",
                "object": "chat.completion.chunk",
                "created": created,
                "model": model,
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            }
            self.wfile.write(f"data: {json.dumps(final_chunk)}\n\n".encode("utf-8"))
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
            return

        self._send_json(
            200,
            {
                "id": "chatcmpl-mock",
                "object": "chat.completion",
                "created": created,
                "model": model,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": answer},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 12, "completion_tokens": 6, "total_tokens": 18},
            },
        )


def main() -> None:
    host = os.environ.get("MOCK_HOST", "0.0.0.0")
    port = int(os.environ.get("MOCK_PORT", "9000"))
    server = MockOpenAIServer((host, port))

    def _stop(_signum: int, _frame: Any) -> None:
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    print(f"mock-openai listening on {host}:{port}", flush=True)
    try:
        server.serve_forever()
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
