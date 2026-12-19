"""counter.world talks MCP over Streamable HTTP with the app token, and nothing else."""

import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

from counter.tests.support import envelope, outage, refused
from counter.world import ToolError, WorldClient, WorldError, mcp_transport

RESULTS = {
    "things_get": envelope({"thing": {"id": "X-1"}}, "things_get"),
    "things_refuse": refused("thing_unknown", "things_refuse"),
    "things_down": outage("things_down"),
}


class _Mcp(BaseHTTPRequestHandler):
    """A world door that wants initialize first, then the session id on every call."""

    protocol_version = "HTTP/1.1"

    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        message = json.loads(raw.decode("utf-8"))
        server = self.server
        server.seen.append((message.get("method"), self.headers.get("Authorization"),
                            self.headers.get("Mcp-Session-Id")))
        method = message.get("method")
        if method == "initialize":
            self._json(200, {"jsonrpc": "2.0", "id": message["id"],
                             "result": {"protocolVersion": "2025-06-18"}}, session="s-1")
            return
        if method == "notifications/initialized":
            self.send_response(202)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if self.headers.get("Mcp-Session-Id") != "s-1":
            self._json(400, {"error": "no session"})
            return
        name = message["params"]["name"]
        if name == "flaky" and server.flaky > 0:
            server.flaky -= 1
            self._json(503, {"error": "unavailable"})
            return
        value = RESULTS.get(name, envelope({"tool": name, "args": message["params"]["arguments"]}, name))
        result = {"content": [{"type": "text", "text": json.dumps(value)}]}
        body = "event: message\ndata: " + json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": result}) + "\n\n"
        data = body.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _json(self, status, body, session=None):
        data = json.dumps(body).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        if session:
            self.send_header("Mcp-Session-Id", session)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, fmt, *args):
        return


class TransportTest(unittest.TestCase):
    def setUp(self):
        self.server = HTTPServer(("127.0.0.1", 0), _Mcp)
        self.server.seen = []
        self.server.flaky = 0
        self.thread = threading.Thread(target=self.server.serve_forever)
        self.thread.daemon = True
        self.thread.start()
        self.url = "http://127.0.0.1:%s/mcp/%s" % (self.server.server_address[1], id(self))

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def test_initialize_then_call_with_the_session_and_the_app_token(self):
        value = mcp_transport(self.url, "app-tok", "things_list", {"id": "X-1"})
        self.assertEqual(value, {"tool": "things_list", "args": {"id": "X-1"}})
        methods = [item[0] for item in self.server.seen]
        self.assertEqual(methods[:3], ["initialize", "notifications/initialized", "tools/call"])
        self.assertTrue(all(item[1] == "Bearer app-tok" for item in self.server.seen))
        self.assertEqual(self.server.seen[-1][2], "s-1")

    def test_a_second_call_reuses_the_session(self):
        mcp_transport(self.url, "app-tok", "a", {})
        mcp_transport(self.url, "app-tok", "b", {})
        self.assertEqual([item[0] for item in self.server.seen].count("initialize"), 1)

    def test_every_result_comes_back_without_its_layers(self):
        self.assertEqual(mcp_transport(self.url, "app-tok", "things_get", {}), {"thing": {"id": "X-1"}})

    def test_a_refusal_is_data_not_an_exception(self):
        value = mcp_transport(self.url, "app-tok", "things_refuse", {})
        self.assertTrue(value["refused"])
        self.assertEqual(value["error"], "thing_unknown")

    def test_an_http_503_or_an_outage_result_raises_a_retryable_error(self):
        self.server.flaky = 1
        for name in ("flaky", "things_down"):
            with self.assertRaises(ToolError) as caught:
                mcp_transport(self.url, "app-tok", name, {})
            self.assertEqual(caught.exception.status, 503, name)


class ClientTest(unittest.TestCase):
    def test_the_world_url_must_be_https(self):
        with self.assertRaises(WorldError):
            WorldClient("http://world.example/mcp", "app-tok")

    def test_calls_go_through_the_transport_with_the_token(self):
        seen = []
        client = WorldClient("https://world.example/mcp", "app-tok",
                             transport=lambda url, token, name, args: seen.append((url, token, name, args)) or {"ok": 1})
        self.assertEqual(client.call("things_get", {"id": "X-1"}), {"ok": 1})
        self.assertEqual(seen, [("https://world.example/mcp", "app-tok", "things_get", {"id": "X-1"})])


if __name__ == "__main__":
    unittest.main()
