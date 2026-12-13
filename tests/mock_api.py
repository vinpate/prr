"""Tiny scripted stand-in for the Anthropic Messages API (streaming), for offline tests.

The real Claude Code binary is pointed at it with ANTHROPIC_BASE_URL and a dummy key, so the
tests exercise the actual flags, tool permissions, hooks and structured output without any
credentials or network access. `script(body) -> list[block]` decides each response.
"""

from __future__ import annotations

import http.server
import json
import socketserver
import threading


class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "mock"

    def log_message(self, *args):
        pass

    def _json(self, payload: dict) -> None:
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(payload).encode())

    def do_GET(self):
        self.server.log.append(("GET", self.path, None))
        self._json({"data": []})

    def do_POST(self):
        n = int(self.headers.get("content-length") or 0)
        body = json.loads(self.rfile.read(n) or b"{}")
        self.server.log.append(("POST", self.path, body))
        if not self.path.startswith("/v1/messages") or "count_tokens" in self.path:
            self._json({"input_tokens": 10})
            return
        blocks = self.server.script(body)
        stop = "tool_use" if any(b["type"] == "tool_use" for b in blocks) else "end_turn"
        if not body.get("stream"):
            self._json({"id": "msg_1", "type": "message", "role": "assistant", "model": body.get("model"),
                        "content": blocks, "stop_reason": stop, "usage": {"input_tokens": 10, "output_tokens": 5}})
            return
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.end_headers()

        def ev(name: str, data: dict) -> None:
            self.wfile.write(f"event: {name}\ndata: {json.dumps(data)}\n\n".encode())

        ev("message_start", {"type": "message_start", "message": {
            "id": "msg_1", "type": "message", "role": "assistant", "model": body.get("model"), "content": [],
            "stop_reason": None, "usage": {"input_tokens": 10, "output_tokens": 1}}})
        for i, b in enumerate(blocks):
            if b["type"] == "text":
                ev("content_block_start", {"type": "content_block_start", "index": i, "content_block": {"type": "text", "text": ""}})
                ev("content_block_delta", {"type": "content_block_delta", "index": i, "delta": {"type": "text_delta", "text": b["text"]}})
            else:
                ev("content_block_start", {"type": "content_block_start", "index": i, "content_block": {
                    "type": "tool_use", "id": b["id"], "name": b["name"], "input": {}}})
                ev("content_block_delta", {"type": "content_block_delta", "index": i, "delta": {
                    "type": "input_json_delta", "partial_json": json.dumps(b["input"])}})
            ev("content_block_stop", {"type": "content_block_stop", "index": i})
        ev("message_delta", {"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None},
                             "usage": {"output_tokens": 5}})
        ev("message_stop", {"type": "message_stop"})


class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True


def start(script):
    s = Server(("127.0.0.1", 0), Handler)
    s.script = script
    s.log = []
    threading.Thread(target=s.serve_forever, daemon=True).start()
    return s


def url(server) -> str:
    return f"http://127.0.0.1:{server.server_address[1]}"


def system_text(body: dict) -> str:
    sp = body.get("system")
    return sp if isinstance(sp, str) else " ".join(x.get("text", "") for x in (sp or []))


def tool_results(body: dict) -> list[dict]:
    return [c for m in body.get("messages", []) if isinstance(m.get("content"), list)
            for c in m["content"] if c.get("type") == "tool_result"]


def tool_names(body: dict) -> list[str]:
    return [t.get("name") for t in body.get("tools", [])]
