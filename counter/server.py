"""Concurrent HTTP delivery endpoint with the Factory half-deadline budget."""
from __future__ import annotations

import hmac
import json
import logging
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from .kinds import parse_delivery
from .pipeline import Pipeline
from .store import Store


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, handler, pipeline: Pipeline, app_token: str,
                 deadline_seconds: float):
        super().__init__(address, handler)
        self.pipeline = pipeline
        self.app_token = app_token
        self.deadline_seconds = deadline_seconds


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        # HTTP access logs can contain auth headers in some deployments; world-call
        # audit lines are emitted separately by counter.world.
        return

    def _send(self, status: int, payload: dict[str, Any]):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)
        self.close_connection = True

    def _body(self):
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return None
        if length < 0 or length > 1_000_000:
            return None
        raw = self.rfile.read(length)
        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return None

    def do_GET(self):
        if self.path == "/health":
            self._send(200, {"pass": True, "action": "decline", "mutating": []})
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self):
        body = self._body()
        if self.path == "/health":
            self._send(200, {"pass": True, "action": "decline", "mutating": []})
            return
        if self.path != "/deliver":
            self._send(404, {"error": "not found"})
            return
        expected = "Bearer " + self.server.app_token
        supplied = self.headers.get("Authorization", "")
        if not hmac.compare_digest(supplied, expected):
            self._send(401, {"error": "unauthorized"})
            return
        delivery = parse_delivery(body)
        if delivery is None:
            self._send(200, {"request_id": body.get("request_id") if isinstance(body, dict) else "",
                             "status": "rejected", "summary": "invalid delivery"})
            return
        # The virtual clock is business input; machine time is used only to measure
        # the delivery's wall-clock response budget.
        started = time.monotonic()
        budget = max(0.1, self.server.deadline_seconds / 2.0)
        done = threading.Event()
        answer: dict[str, str] = {}

        def work():
            delay = 0.5
            first = True
            while True:
                try:
                    value = self.server.pipeline.handle(delivery)
                except Exception as exc:
                    logging.getLogger("counter.server").exception("delivery worker failed: %s", type(exc).__name__)
                    value = {"status": "deferred", "summary": "work will retry"}
                if first:
                    answer.update(value)
                    done.set()
                    first = False
                if value.get("status") != "deferred":
                    return
                time.sleep(delay)
                delay = min(delay * 2, 30.0)

        thread = threading.Thread(target=work, name="delivery-" + delivery.request_id[:24], daemon=True)
        thread.start()
        done.wait(max(0.0, budget - (time.monotonic() - started)))
        if done.is_set():
            result = dict(answer)
        else:
            result = {"status": "deferred", "summary": "accepted; work continues in the background"}
        result["request_id"] = delivery.request_id
        self._send(200, result)


def serve(config):
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    store = Store(os.path.join(config.state_dir, "state.sqlite"))
    from .world import WorldClient
    world = WorldClient(config.world_url, config.app_token)
    pipeline = Pipeline(world, store)
    try:
        deadline = float(os.environ.get("DELIVERY_DEADLINE_SECONDS", "60"))
    except ValueError:
        deadline = 60.0
    if deadline <= 0:
        deadline = 60.0
    server = _Server((config.bind, config.port), Handler, pipeline, config.app_token, deadline)
    bind, port = server.server_address[:2]
    print("BIND=" + str(bind), flush=True)
    print("PORT=" + str(port), flush=True)
    try:
        server.serve_forever(poll_interval=0.2)
    finally:
        server.server_close()
        store.close()
