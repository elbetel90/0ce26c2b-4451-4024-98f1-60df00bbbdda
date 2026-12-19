"""python -m counter: the harness's contract with every app, whatever the client.

It exits on a factory secret, prints BIND= and PORT=, answers the health probe,
and serves /deliver only with the app token. The harness's health probe and its
smoke delivery carry no ticket: the app must decline them without calling the world.
"""

import json
import ssl
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
import os
import select
import subprocess
import sys
import time
import unittest
from pathlib import Path

from urllib.request import Request, urlopen
from urllib.error import HTTPError

ROOT = Path(__file__).resolve().parents[2]


class ProcessTest(unittest.TestCase):
    """Every test here starts the app; _FILES_AT_START is taken before the first one."""

    def _exits(self, secret):
        proc = subprocess.run(
            [sys.executable, "-m", "counter"],
            cwd=str(ROOT),
            env=_env(dict(secret, APP_TOKEN="app-tok")),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=5,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertNotIn(b"BIND=", proc.stdout)

    def test_a_factory_token_or_registration_secret_exits_before_listen(self):
        self._exits({"FACTORY_TOKEN": "factory-token-value"})
        self._exits({"REGISTRATION_SECRET": "reg-secret-value"})

    def test_health_smoke_and_the_app_token(self):
        proc = subprocess.Popen(
            [sys.executable, "-m", "counter"],
            cwd=str(ROOT),
            env=_env({"APP_TOKEN": "app-tok", "PORT": "0"}),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            bind, port = _banner(proc)
            # Loopback by default: the harness refuses any other bind, BIND set or not.
            self.assertEqual(bind, "127.0.0.1")
            probe = {"fixture": "E5", "final_sale": True, "reason": "changed mind"}
            status, health = _post(port, "/health", probe)
            self.assertEqual(status, 200)
            self.assertEqual((health["pass"], health["action"], health["mutating"]), (True, "decline", []))
            status, smoke = _post(port, "/deliver", {
                "kind": "ticket.created", "virtual_now": "2026-12-14T00:00:00Z",
                "request_id": "smoke-1", "payload": probe}, "app-tok")
            self.assertEqual(status, 200)
            self.assertEqual((smoke["status"], smoke["summary"]), ("handled", "decline"))
            status, unknown = _post(port, "/deliver", {
                "kind": "no.such.kind", "virtual_now": "2026-12-14T00:00:00Z",
                "request_id": "x-1", "payload": {}}, "app-tok")
            self.assertEqual(status, 200)
            self.assertEqual(unknown["status"], "rejected")
            # World events arrive as kind "webhook"; an approval for an unknown id is still a known kind.
            status, event = _post(port, "/deliver", {
                "kind": "webhook", "virtual_now": "2026-12-14T00:00:00Z", "request_id": "webhook:wh-1",
                "payload": {"type": "approval.decided", "timestamp": "2026-12-14T00:00:00Z",
                            "data": {"approval_id": "ap-none", "decision": "approved"}}}, "app-tok")
            self.assertEqual(status, 200)
            self.assertNotEqual(event.get("summary"), "unknown kind")
            # Every kind in CONTRACT.md is answered, never rejected: a settled refund, an event
            # type the contract does not name, and a scheduled job nobody described.
            for request_id, kind, payload in (
                ("webhook:wh-2", "webhook", {"type": "refund.settled", "timestamp": "2026-12-14T00:00:00Z",
                                             "data": {"refund_id": "rf_none", "order_id": "O-1",
                                                      "amount": 100, "status": "settled"}}),
                ("webhook:wh-3", "webhook", {"type": "some.other_event", "timestamp": "2026-12-14T00:00:00Z",
                                             "data": {}}),
                ("schedule-1", "schedule.no_such_job", {"job": "no_such_job"}),
            ):
                status, answer = _post(port, "/deliver", {
                    "kind": kind, "virtual_now": "2026-12-14T00:00:00Z", "request_id": request_id,
                    "payload": payload}, "app-tok")
                self.assertEqual(status, 200)
                self.assertIn(answer["status"], ("handled", "deferred"), (kind, payload.get("type"), answer))
            denied, _body = _post(port, "/deliver", {
                "kind": "ticket.created", "virtual_now": "2026-12-14T00:00:00Z",
                "request_id": "x-2", "payload": {}})
            self.assertEqual(denied, 401)
        finally:
            _stop(proc)

    def test_the_smoke_delivery_does_not_change_later_tickets(self):
        _smoke_then_ticket(self, {"APP_TOKEN": "app-tok", "PORT": "0"})

    def test_deliveries_are_served_at_the_same_time(self):
        _burst(self, {"APP_TOKEN": "app-tok", "PORT": "0"})

    def test_the_app_writes_nothing_into_its_own_folder(self):
        _smoke_then_ticket(self, {"APP_TOKEN": "app-tok", "PORT": "0"})
        added = sorted(_own_files() - _FILES_AT_START)
        self.assertEqual(added, [], "the app's files belong in APP_STATE_DIR, not in its code folder")


def _env(updates):
    env = os.environ.copy()
    env.pop("BIND", None)
    env.pop("FACTORY_TOKEN", None)
    env.pop("REGISTRATION_SECRET", None)
    env["PYTHONUNBUFFERED"] = "1"
    # Every start gets a fresh state folder, the way the harness gives each app its own.
    env["APP_STATE_DIR"] = tempfile.mkdtemp(prefix="app-state-")
    env.update(updates)
    return env


def _own_files():
    """Every file under the app's folder except compiled Python."""
    return {str(path.relative_to(ROOT)) for path in ROOT.rglob("*")
            if path.is_file() and "__pycache__" not in path.parts and path.suffix != ".pyc"}


# Before any test starts the app, so a file any of them leaves behind is seen.
_FILES_AT_START = _own_files()


def _banner(proc):
    pending = b""
    bind = None
    port = None
    deadline = time.time() + 5
    while time.time() < deadline and (bind is None or port is None):
        if proc.poll() is not None:
            break
        ready, _, _ = select.select([proc.stdout], [], [], 0.2)
        if not ready:
            continue
        chunk = os.read(proc.stdout.fileno(), 4096)
        if not chunk:
            break
        pending += chunk
        while b"\n" in pending and (bind is None or port is None):
            line, pending = pending.split(b"\n", 1)
            text = line.decode("utf-8", "replace").strip()
            if text.startswith("BIND="):
                bind = text.split("=", 1)[1].strip()
            elif text.startswith("PORT="):
                port = int(text.split("=", 1)[1].strip())
    if bind is None or port is None:
        err = b""
        if proc.poll() is not None and proc.stderr is not None:
            err = proc.stderr.read()
        raise AssertionError("process did not listen: %s" % err.decode("utf-8", "replace"))
    return bind, port


def _post(port, path, payload, token=None):
    data = json.dumps(payload).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    request = Request("http://127.0.0.1:%s%s" % (port, path), data=data, headers=headers)
    try:
        response = urlopen(request, timeout=2)
        raw = response.read()
        return response.getcode(), json.loads(raw.decode("utf-8"))
    except HTTPError as exc:
        raw = exc.read()
        return exc.code, json.loads(raw.decode("utf-8"))


def _stop(proc):
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=2)
    if proc.stdout:
        proc.stdout.close()
    if proc.stderr:
        proc.stderr.close()


class _World(BaseHTTPRequestHandler):
    """A stand-in world: it records each call and answers that the record is not found."""

    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self.server.calls.append(raw)
        if getattr(self.server, "delay", 0):
            time.sleep(self.server.delay)
        try:
            ident = json.loads(raw.decode("utf-8")).get("id")
        except (ValueError, AttributeError):
            ident = None
        text = json.dumps({"ok": True, "error": None, "grade": None,
                           "data": {"status": "error", "replayed": False, "tool": "any",
                                    "response": {"error": "not_found"}}})
        body = json.dumps({"jsonrpc": "2.0", "id": ident,
                           "result": {"content": [{"type": "text", "text": text}]}}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        return


def _tls_world(case, delay=0.0):
    """A stand-in world over TLS on loopback, serving each call on its own thread.
    Returns (world, cert); world.calls records every call."""
    folder = tempfile.mkdtemp()
    cert, key = os.path.join(folder, "cert.pem"), os.path.join(folder, "key.pem")
    config = os.path.join(folder, "openssl.cnf")
    with open(config, "w") as handle:
        handle.write("[req]\ndistinguished_name=dn\nx509_extensions=ext\nprompt=no\n[dn]\nCN=localhost\n"
                     "[ext]\nsubjectAltName=DNS:localhost,IP:127.0.0.1\nbasicConstraints=critical,CA:TRUE\n")
    try:
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", key,
                        "-out", cert, "-days", "1", "-config", config],
                       check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.CalledProcessError):
        case.skipTest("openssl is not available to make a test certificate")
    world = ThreadingHTTPServer(("127.0.0.1", 0), _World)
    world.daemon_threads = True
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    world.socket = context.wrap_socket(world.socket, server_side=True)
    world.calls = []
    world.delay = delay
    threading.Thread(target=world.serve_forever, daemon=True).start()
    return world, cert


def _smoke_then_ticket(case, env):
    """The harness's smoke delivery must not change how later tickets are served:
    a real ticket after it still goes to the world at WORLD_MCP_URL."""
    world, cert = _tls_world(case)
    env = dict(env, SSL_CERT_FILE=cert,
               WORLD_MCP_URL="https://127.0.0.1:%s/mcp" % world.server_address[1])
    proc = subprocess.Popen([sys.executable, "-m", "counter"], cwd=str(ROOT), env=_env(env),
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        _bind, port = _banner(proc)
        probe = {"fixture": "E5", "final_sale": True, "reason": "changed mind"}
        _post(port, "/deliver", {"kind": "ticket.created", "virtual_now": "2026-12-14T00:00:00Z",
                                 "request_id": "smoke-1", "payload": probe}, "app-tok")
        case.assertEqual(world.calls, [], "the smoke delivery must not call the world")
        ticket = {"kind": "ticket.created", "virtual_now": "2026-12-14T00:00:00Z",
                  "request_id": "real-1", "payload": {"ticket_id": "T-1001"}}
        threading.Thread(target=_quiet_post, args=(port, ticket), daemon=True).start()
        deadline = time.time() + 10
        while not world.calls and time.time() < deadline:
            time.sleep(0.05)
        case.assertTrue(world.calls, "after the smoke delivery a real ticket must still call the world")
    finally:
        _stop(proc)
        world.shutdown()
        world.server_close()


BURST = 6
WORLD_DELAY = 1.0


def _burst(case, env):
    """Deliveries arrive at the same time and each deadline counts from when it was sent
    (CONTRACT.md): several tickets sent at once must be answered about as fast as one,
    not one after another. The stand-in world takes WORLD_DELAY seconds per call."""
    world, cert = _tls_world(case, delay=WORLD_DELAY)
    env = dict(env, SSL_CERT_FILE=cert,
               WORLD_MCP_URL="https://127.0.0.1:%s/mcp" % world.server_address[1])
    proc = subprocess.Popen([sys.executable, "-m", "counter"], cwd=str(ROOT), env=_env(env),
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        _bind, port = _banner(proc)
        answers = {}
        start = time.time()

        def send(index):
            ticket = {"kind": "ticket.created", "virtual_now": "2026-12-14T00:00:00Z",
                      "request_id": "burst-%d" % index,
                      "payload": {"ticket_id": "T-20%02d" % index, "order_id": "O-20%02d" % index}}
            data = json.dumps(ticket).encode("utf-8")
            request = Request("http://127.0.0.1:%s/deliver" % port, data=data, headers={
                "Content-Type": "application/json", "Authorization": "Bearer app-tok"})
            try:
                status = urlopen(request, timeout=55).getcode()
            except HTTPError as exc:
                status = exc.code
            except Exception as exc:
                status = type(exc).__name__
            answers[index] = (status, time.time() - start)

        threads = [threading.Thread(target=send, args=(index,), daemon=True) for index in range(BURST)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)
        statuses = sorted(str(status) for status, _took in answers.values())
        case.assertEqual(statuses, ["200"] * BURST, "every delivery in a burst is answered")
        times = sorted(took for _status, took in answers.values())
        first, last = times[0], times[-1]
        # One after another, the last answer would come about BURST times later than the first.
        case.assertLessEqual(
            last, first * 2.5 + 2 * WORLD_DELAY,
            "%d deliveries sent at once took %.1fs; the first took %.1fs: serve each delivery on "
            "its own thread (CONTRACT.md)" % (BURST, last, first))
    finally:
        _stop(proc)
        world.shutdown()
        world.server_close()


def _quiet_post(port, payload):
    try:
        data = json.dumps(payload).encode("utf-8")
        urlopen(Request("http://127.0.0.1:%s/deliver" % port, data=data, headers={
            "Content-Type": "application/json", "Authorization": "Bearer app-tok"}), timeout=15).read()
    except Exception:
        pass


if __name__ == "__main__":
    unittest.main()
