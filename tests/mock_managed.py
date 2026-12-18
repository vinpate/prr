"""A small stand-in for the Managed Agents API (beta), for driving the real `anthropic` SDK offline.

It implements only what steward uses: environments, agents, files, sessions, session events (SSE) and
archive. Shapes follow the SDK's own type definitions; this proves steward's requests serialize and its
event loop works, not that the hosted service behaves the same way. Like the API, it rejects a model
the SDK's Managed Agents model list does not name (such as the alias "opus") and a budget amount that
is not whole cents, and it reports a session's
list cost in cents. `script(agent, session, text)` returns the `report` tool input for a stage (or
None to end without reporting). `list_cost` (cents, or None to leave it out) and `status` set what a
retrieved session reports.
"""

from __future__ import annotations

import http.server
import itertools
import json
import queue
import re
import threading
from datetime import UTC, datetime
from typing import get_args

from anthropic.types.beta.beta_managed_agents_model_param import BetaManagedAgentsModelParam

from tests.mock_api import Server, url  # noqa: F401 - url is part of this module's interface

NOW = datetime.now(UTC).isoformat()
# The model IDs the pinned SDK lists for Managed Agents: the Literal in Union[Literal[...], str].
SDK_MODEL_IDS = frozenset(get_args(get_args(BetaManagedAgentsModelParam)[0]))
MODELS = SDK_MODEL_IDS  # what the mock accepts
CENTS = re.compile(r"[1-9][0-9]*")  # money amounts: whole minor units, no leading zeros ("2500" is $25.00)


def budget_error(budget: dict | None) -> str:
    """The API's 400 message for a session budget it rejects, or "" when it accepts it."""
    if budget is None:
        return ""
    cost = budget.get("max_list_cost") or {}
    if budget.get("type") != "limit":
        return 'budget.type: must be "limit"'
    amount = cost.get("amount")
    if not isinstance(amount, str) or not CENTS.fullmatch(amount):
        return 'budget.max_list_cost.amount: must be a whole number of cents with no leading zeros, such as "2500"'
    if cost.get("currency") != "USD":
        return 'budget.max_list_cost.currency: must be "USD"'
    return ""


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, obj, status=200):
        b = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def _invalid(self, message):
        return self._send({"type": "error", "error": {"type": "invalid_request_error", "message": message}}, 400)

    def _body(self):
        n = int(self.headers.get("content-length") or 0)
        raw = self.rfile.read(n) if n else b""
        if "multipart/form-data" in (self.headers.get("content-type") or ""):
            return {"_multipart_bytes": len(raw), "_raw": raw[:2000].decode(errors="replace")}
        return json.loads(raw or b"{}")

    def do_POST(self):
        srv = self.server
        body = self._body()
        srv.log.append(("POST", self.path.split("?")[0], body, dict(self.headers)))
        path = self.path.split("?")[0]
        if path == "/v1/environments":
            return self._send({"id": "env_1", "type": "environment", "name": body.get("name"), "config": body.get("config"),
                               "created_at": NOW, "updated_at": NOW, "metadata": {}})
        if path == "/v1/agents":
            model = body.get("model")
            model_id = model.get("id") if isinstance(model, dict) else model
            if model_id not in MODELS:
                return self._invalid(f'model.id: model "{model_id}": model is not supported')
            aid = f"agent_{next(srv.ids)}"
            srv.agents[aid] = body
            return self._send({"id": aid, "type": "agent", "version": 1, **body, "created_at": NOW, "updated_at": NOW})
        if path == "/v1/files":
            fid = f"file_{next(srv.ids)}"
            srv.files.add(fid)
            return self._send({"id": fid, "type": "file", "filename": "f", "mime_type": "text/plain", "size_bytes": 1,
                               "created_at": NOW, "downloadable": False})
        if path == "/v1/sessions":
            if problem := budget_error(body.get("budget")):
                return self._invalid(problem)
            sid = f"sesn_{next(srv.ids)}"
            srv.sessions[sid] = {"body": body, "q": queue.Queue(), "archived": False}
            return self._send(self._session(sid))
        if path.endswith("/archive") and path.startswith("/v1/agents/"):
            aid = path.split("/")[3]
            srv.archived_agents.append(aid)
            return self._send({"id": aid, "type": "agent", "version": 1, **srv.agents.get(aid, {}),
                               "created_at": NOW, "updated_at": NOW, "archived_at": NOW})
        if path.endswith("/archive") and path.startswith("/v1/sessions/"):
            sid = path.split("/")[3]
            srv.sessions[sid]["archived"] = True
            return self._send(self._session(sid))
        if path.endswith("/events") and path.startswith("/v1/sessions/"):
            sid = path.split("/")[3]
            for ev in body.get("events", []):
                srv.sessions[sid]["q"].put(ev)
            return self._send({"data": []})
        return self._send({"type": "error", "error": {"type": "not_found_error", "message": path}}, 404)

    def _session(self, sid):
        s = self.server.sessions[sid]
        cost = self.server.list_cost
        usage = {} if cost is None else {"list_cost": {"amount": cost, "currency": "USD"}}  # cents
        return {"id": sid, "type": "session", "status": self.server.status, "environment_id": "env_1", "metadata": {},
                "agent": {"id": s["body"].get("agent"), "type": "agent"}, "resources": [], "vault_ids": [],
                "created_at": NOW, "updated_at": NOW, "outcome_evaluations": [], "stats": {},
                "async_tools": {"type": "disabled"}, "usage": usage, "archived_at": NOW if s["archived"] else None}

    def do_GET(self):
        srv = self.server
        path = self.path.split("?")[0]
        srv.log.append(("GET", path, None, dict(self.headers)))
        if path.startswith("/v1/sessions/") and path.endswith("/events/stream"):
            sid = path.split("/")[3]
            s = srv.sessions[sid]
            self.send_response(200)
            self.send_header("content-type", "text/event-stream")
            self.end_headers()

            def emit(ev):
                ev = {"id": f"ev_{next(srv.ids)}", "processed_at": NOW, **ev}
                self.wfile.write(f"event: {ev['type']}\ndata: {json.dumps(ev)}\n\n".encode())
                self.wfile.flush()

            first = s["q"].get(timeout=20)  # the user.message steward sends after opening the stream
            text = " ".join(c.get("text", "") for c in first.get("content", []))
            agent = srv.agents.get(s["body"].get("agent"), {})
            emit({"type": "session.status_running"})
            emit({"type": "agent.tool_use", "name": "read", "input": {"file_path": "/workspace/review/context.md"}})
            result = srv.script(agent, s["body"], text)
            if result is not None:
                emit({"type": "agent.custom_tool_use", "name": "report", "input": result})
                ack = s["q"].get(timeout=20)
                srv.acks.append(ack)
            emit({"type": "session.status_idle", "stop_reason": {"type": "end_turn"}})
            return
        if path.startswith("/v1/sessions/"):
            return self._send(self._session(path.split("/")[3]))
        return self._send({"type": "error", "error": {"type": "not_found_error", "message": path}}, 404)

    def do_DELETE(self):
        path = self.path.split("?")[0]
        self.server.log.append(("DELETE", path, None, dict(self.headers)))
        if path.startswith("/v1/files/"):
            fid = path.split("/")[3]
            self.server.files.discard(fid)
            return self._send({"id": fid, "type": "file_deleted"})
        return self._send({}, 404)


def start(script):
    s = Server(("127.0.0.1", 0), Handler)
    s.script, s.log, s.ids = script, [], itertools.count(1)
    s.agents, s.sessions, s.files, s.acks, s.archived_agents = {}, {}, set(), [], []
    s.list_cost, s.status = "37", "idle"
    threading.Thread(target=s.serve_forever, daemon=True).start()
    return s
