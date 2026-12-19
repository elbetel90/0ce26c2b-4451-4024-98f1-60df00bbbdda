"""MCP Streamable HTTP client and three-layer result normalization."""
from __future__ import annotations

import json
import logging
import threading
import urllib.error
import urllib.request
from typing import Any, Callable
from urllib.parse import urlsplit


class WorldError(RuntimeError):
    pass


class ToolError(WorldError):
    def __init__(self, message: str, status: int = 502):
        super().__init__(message)
        self.status = status


def _error_code(value: Any) -> str:
    if isinstance(value, dict):
        err = value.get("error")
        if isinstance(err, dict):
            return str(err.get("code") or err.get("message") or "tool_error")
        if err is not None:
            return str(err)
    return "tool_error"


def unwrap(value: Any) -> Any:
    """Unwrap the factory call record; refusal is data, outages are retryable."""
    if not isinstance(value, dict):
        return value
    if value.get("ok") is False:
        code = _error_code(value)
        status = value.get("status") or (value.get("error", {}).get("status") if isinstance(value.get("error"), dict) else None)
        if code == "service_unavailable" or status == 503:
            raise ToolError(code, 503)
        return {"refused": True, "error": code, "detail": value.get("error")}
    data = value.get("data")
    if isinstance(data, dict):
        # A full world call record: the response, not the record, is the tool result.
        if "status" in data and "response" in data:
            response = data.get("response")
            if data.get("status") == "error":
                code = _error_code(response)
                if code == "service_unavailable":
                    raise ToolError(code, 503)
                return {"refused": True, "error": code, "detail": response}
            return response
        # Some wrappers include only the data layer.
        return data
    # Bare HTTP/MCP refusal forms.
    if value.get("error") == "service_unavailable" or value.get("status") == 503:
        raise ToolError(_error_code(value), 503)
    if "error" in value and value.get("ok") is not True:
        return {"refused": True, "error": _error_code(value), "detail": value.get("error")}
    return value


_sessions: dict[tuple[str, str], str | None] = {}
_session_lock = threading.Lock()
_rpc_ids = iter(range(1, 2**62))
_rpc_lock = threading.Lock()


def _next_id():
    with _rpc_lock:
        return next(_rpc_ids)


def _http_post(url: str, token: str, message: dict[str, Any], session: str | None = None,
               timeout: float = 20.0):
    headers = {
        "Authorization": "Bearer " + token,
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    if session:
        headers["Mcp-Session-Id"] = session
    request = urllib.request.Request(url, data=json.dumps(message).encode("utf-8"), headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read()
            return response.status, dict(response.headers.items()), body
    except urllib.error.HTTPError as exc:
        body = exc.read()
        if exc.code == 503:
            raise ToolError("world HTTP 503", 503) from exc
        raise ToolError("world HTTP %s: %s" % (exc.code, body[:300].decode("utf-8", "replace")), exc.code) from exc
    except (TimeoutError, OSError, urllib.error.URLError) as exc:
        raise ToolError("world transport unavailable: %s" % type(exc).__name__, 503) from exc


def _parse_mcp_body(body: bytes) -> dict[str, Any]:
    text = body.decode("utf-8", "replace").strip()
    if not text:
        return {}
    # Streamable HTTP can return a single JSON object or SSE messages.
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except (ValueError, TypeError):
        pass
    for line in text.splitlines():
        if line.startswith("data:"):
            try:
                parsed = json.loads(line[5:].strip())
                if isinstance(parsed, dict):
                    return parsed
            except (ValueError, TypeError):
                continue
    raise ToolError("invalid MCP response", 502)


def _request_rpc(url: str, token: str, method: str, params: dict[str, Any] | None,
                 session: str | None = None):
    ident = _next_id()
    msg: dict[str, Any] = {"jsonrpc": "2.0", "id": ident, "method": method}
    if params is not None:
        msg["params"] = params
    status, headers, body = _http_post(url, token, msg, session)
    if status >= 400:
        raise ToolError("world HTTP %s" % status, 503 if status == 503 else status)
    return _parse_mcp_body(body), headers


def _start_session(url: str, token: str):
    key = (url, token)
    with _session_lock:
        if key in _sessions:
            return _sessions[key]
    host = urlsplit(url).hostname or "localhost"
    response, headers = _request_rpc(url, token, "initialize", {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "counter", "version": "1.0"},
    })
    if "error" in response:
        raise ToolError("MCP initialize failed", 502)
    session = headers.get("Mcp-Session-Id") or headers.get("mcp-session-id")
    # A server may not require sessions; if it does, it returned the id above.
    _http_post(url, token, {"jsonrpc": "2.0", "method": "notifications/initialized"}, session)
    with _session_lock:
        _sessions[key] = session
    return session


def mcp_transport(url: str, token: str, name: str, args: dict[str, Any]) -> Any:
    session = _start_session(url, token)
    response, _headers = _request_rpc(url, token, "tools/call", {"name": name, "arguments": args}, session)
    if "error" in response:
        err = response.get("error")
        code = str(err.get("code") or err.get("message") or "mcp_error") if isinstance(err, dict) else str(err)
        if code == "service_unavailable":
            raise ToolError(code, 503)
        return {"refused": True, "error": code}
    result = response.get("result", {})
    content = result.get("content", []) if isinstance(result, dict) else []
    for part in content:
        if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str):
            try:
                return unwrap(json.loads(part["text"]))
            except json.JSONDecodeError:
                return {"text": part["text"]}
    # Handle structuredContent where the server uses it instead of text.
    if isinstance(result, dict) and "structuredContent" in result:
        return unwrap(result["structuredContent"])
    if isinstance(result, dict) and result.get("isError"):
        return {"refused": True, "error": "mcp_tool_error"}
    return result


class WorldClient:
    def __init__(self, url: str, token: str,
                 transport: Callable[[str, str, str, dict[str, Any]], Any] | None = None):
        if urlsplit(url).scheme != "https":
            raise WorldError("WORLD_MCP_URL must use HTTPS")
        self.url = url
        self.token = token
        self.transport = transport or mcp_transport

    def call(self, name: str, args: dict[str, Any]) -> Any:
        try:
            result = self.transport(self.url, self.token, name, args)
            value = unwrap(result)
            status = "error" if isinstance(value, dict) and value.get("refused") else "ok"
            preview = json.dumps(value, ensure_ascii=False, default=str)[:500]
            logging.getLogger("counter.world").info("world_call tool=%s args=%s data.status=%s response=%s",
                name, json.dumps(args, ensure_ascii=False, sort_keys=True, default=str), status, preview)
            return value
        except ToolError as exc:
            logging.getLogger("counter.world").warning("world_call tool=%s args=%s data.status=error response=%s",
                name, json.dumps(args, ensure_ascii=False, sort_keys=True, default=str), str(exc)[:500])
            raise
        except Exception as exc:
            logging.getLogger("counter.world").exception("world_call tool=%s args=%s data.status=error response=%s",
                name, json.dumps(args, ensure_ascii=False, sort_keys=True, default=str), str(exc)[:500])
            raise ToolError("world call failed: %s" % type(exc).__name__, 502) from exc
