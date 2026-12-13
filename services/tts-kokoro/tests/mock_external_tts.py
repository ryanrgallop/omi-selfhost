from __future__ import annotations

import json
import math
import os
import struct
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HOST = os.getenv("MOCK_HOST", "0.0.0.0")
PORT = int(os.getenv("MOCK_PORT", "9002"))
SAMPLE_RATE = 24_000
REQUESTS: list[dict] = []


def generate_sine_pcm(duration_s: float = 0.75, freq_hz: float = 440.0) -> bytes:
    total_samples = int(SAMPLE_RATE * duration_s)
    samples = [
        int(12000.0 * math.sin(2.0 * math.pi * freq_hz * i / SAMPLE_RATE))
        for i in range(total_samples)
    ]
    return struct.pack(f"<{total_samples}h", *samples)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def _send_json(self, status: int, body: dict) -> None:
        raw = json.dumps(body).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        if self.path == "/health":
            return self._send_json(200, {"status": "ok"})
        if self.path == "/requests":
            return self._send_json(200, {"requests": REQUESTS})
        return self._send_json(404, {"error": "not found"})

    def do_POST(self):
        if self.path == "/reset":
            REQUESTS.clear()
            return self._send_json(200, {"ok": True})
        if self.path != "/v1/audio/speech":
            return self._send_json(404, {"error": "not found"})

        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        REQUESTS.append(
            {
                "authorization": self.headers.get("Authorization"),
                "body": body,
            }
        )

        text = str(body.get("input") or "")
        if "__EMPTY__" in text:
            self.send_response(200)
            self.send_header("Content-Type", "audio/pcm")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if "__ERR_500__" in text:
            return self._send_json(500, {"error": "simulated upstream failure"})

        pcm = generate_sine_pcm(duration_s=0.75, freq_hz=440.0)
        # Emit intentionally odd-sized chunk boundaries to exercise 16-bit sample re-alignment.
        self.send_response(200)
        self.send_header("Content-Type", "audio/pcm")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        offset = 0
        chunk_sizes = [3333, 5555, 7777, 16384]
        idx = 0
        while offset < len(pcm):
            size = chunk_sizes[idx % len(chunk_sizes)]
            idx += 1
            part = pcm[offset : offset + size]
            offset += len(part)
            self.wfile.write(f"{len(part):x}\r\n".encode("ascii") + part + b"\r\n")
            self.wfile.flush()
        self.wfile.write(b"0\r\n\r\n")
        self.wfile.flush()


def main() -> None:
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    server.daemon_threads = True
    server.serve_forever()


if __name__ == "__main__":
    main()
