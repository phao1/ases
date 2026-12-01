"""Loopback gateway that meters upstream calls and enforces per-request windows."""

import http.client
import json
import re
import time
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote

from ases import config
from ases.ledger import Ledger

_Response = tuple[int, list[tuple[str, str]], bytes]
Upstream = Callable[[str, str, bytes | None, dict], _Response]

_ROUTE = re.compile(r"/r/([^/]+)/w/([0-9]+)(/v1/.*)")
_HOP_HEADERS = {
    "connection", "content-encoding", "content-length", "keep-alive",
    "proxy-authenticate", "proxy-authorization", "proxy-connection",
    "te", "trailer", "transfer-encoding", "upgrade",
}


def _route(target: str) -> tuple[str, int, str] | None:
    path, separator, query = target.partition("?")
    if path.startswith("/v1/"):
        return "default", 0, target
    match = _ROUTE.fullmatch(path)
    if match is None:
        return None
    run_id, window, path = match.groups()
    try:
        return unquote(run_id), int(window), path + separator + query
    except ValueError:
        return None


def _headers_to_forward(headers: list[tuple[str, str]]) -> list[tuple[str, str]]:
    nominated = {
        field.strip().lower()
        for name, value in headers if name.lower() == "connection"
        for field in value.split(",")
    }
    blocked = _HOP_HEADERS | nominated
    return [(name, value) for name, value in headers if name.lower() not in blocked]


def _https_upstream(method: str, path: str, body: bytes | None, headers: dict) -> _Response:
    connection = http.client.HTTPSConnection(config.UPSTREAM_HOST, timeout=600)
    try:
        connection.request(method, path, body=body, headers=headers)
        response = connection.getresponse()
        return response.status, response.getheaders(), response.read()
    finally:
        connection.close()


def _json_object(body: bytes) -> dict:
    try:
        value = json.loads(body)
    except (ValueError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


def _rewrite(body: bytes | None, request: dict, no_think: bool) -> bytes | None:
    if "messages" not in request:
        return body
    streaming = request.get("stream") is True
    if no_think:
        request["thinking"] = {"type": "disabled"}
    if streaming:
        options = request.get("stream_options")
        if not isinstance(options, dict):
            options = {}
        request["stream_options"] = {**options, "include_usage": True}
    return json.dumps(request).encode() if no_think or streaming else body


def _response_usage(body: bytes) -> dict:
    usage = _json_object(body).get("usage")
    if isinstance(usage, dict):
        return usage
    last = {}
    for line in body.splitlines():
        line = line.lstrip()
        if line.startswith(b"data:"):
            usage = _json_object(line[5:].strip()).get("usage")
            if isinstance(usage, dict):
                last = usage
    return last


def _token_count(usage: dict, field: str, default: int = 0) -> int:
    value = usage.get(field)
    return value if type(value) is int and value >= 0 else default


def _error(status: int, message: str, kind: str, code: str) -> _Response:
    body = json.dumps({"error": {"message": message, "type": kind, "code": code}}).encode()
    return status, [("Content-Type", "application/json")], body


def make_server(port: int, key: str, ledger: Ledger, budget_usd: float, *,
                no_think: bool = True, upstream: Upstream | None = None) -> ThreadingHTTPServer:
    forward = _https_upstream if upstream is None else upstream

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            pass

        def do_GET(self) -> None:
            self._handle_request()

        def do_POST(self) -> None:
            self._handle_request()

        def _read_body(self) -> bytes:
            length = int(self.headers.get("Content-Length", "0"))
            if length < 0:
                raise ValueError("Negative Content-Length")
            body = self.rfile.read(length)
            if len(body) != length:
                raise ValueError("Incomplete request body")
            return body

        def _call_upstream(self, path: str, body: bytes | None) -> _Response:
            headers = {
                name: value for name, value in _headers_to_forward(list(self.headers.items()))
                if name.lower() not in {"authorization", "host", "accept-encoding"}
            }
            headers["Authorization"] = f"Bearer {key}"
            headers["Accept-Encoding"] = "identity"
            if body is not None:
                headers["Content-Length"] = str(len(body))
            try:
                return forward(self.command, path, body, headers)
            except Exception:
                # Upstream exceptions can contain request headers.
                return _error(502, "ASES upstream request failed", "upstream_error", "upstream_error")

        def _respond(self, status: int, headers: list[tuple[str, str]], body: bytes) -> None:
            self.send_response_only(status)
            for name, value in _headers_to_forward(headers):
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _handle_request(self) -> None:
            route = _route(self.path)
            if route is None:
                self._respond(*_error(404, "Unknown gateway route", "invalid_request_error", "not_found"))
                return
            run_id, window, path = route
            ts = time.time()
            started = time.monotonic()
            post = self.command == "POST"
            raw = None
            invalid_body = False
            if post:
                try:
                    raw = self._read_body()
                except (ValueError, OverflowError):
                    invalid_body = True

            request = _json_object(raw) if raw else {}
            raw = _rewrite(raw, request, no_think)
            budget_exhausted = ledger.total_cost() >= budget_usd
            if budget_exhausted:
                response = _error(429, "ASES budget exhausted", "budget_exhausted", "budget_exhausted")
            elif invalid_body:
                response = _error(400, "Invalid request body", "invalid_request_error", "invalid_body")
            else:
                response = self._call_upstream(path, raw)

            # Buffer the entire response so even SSE can be rejected before any bytes reach the client.
            usage = _response_usage(response[2])
            prompt_tokens = _token_count(usage, "prompt_tokens")
            rejected = 0 < window < prompt_tokens
            if rejected:
                message = (
                    f"This model's maximum context length is {window} tokens. "
                    f"However, you requested {prompt_tokens} tokens in the messages. "
                    "Please reduce the length of the messages."
                )
                response = _error(400, message, "invalid_request_error", "context_length_exceeded")

            if post or budget_exhausted:
                model = request.get("model")
                if not isinstance(model, str):
                    model = None
                max_tokens = request.get("max_tokens")
                if max_tokens is None:
                    max_tokens = request.get("max_completion_tokens")
                messages, tools = request.get("messages"), request.get("tools")
                completion_tokens = _token_count(usage, "completion_tokens")
                cache_hit = _token_count(usage, "prompt_cache_hit_tokens")
                cache_miss = _token_count(usage, "prompt_cache_miss_tokens", prompt_tokens)
                peak = config.is_peak()
                cost = config.cost_usd(
                    model if model is not None else config.MODEL,
                    cache_hit, cache_miss, completion_tokens, peak=peak,
                )
                entry = {
                    "ts": ts,
                    "run_id": run_id,
                    "window": window,
                    "model": model,
                    "status": response[0],
                    "rejected": rejected,
                    "n_msgs": len(messages) if isinstance(messages, list) else 0,
                    "n_tools": len(tools) if isinstance(tools, list) else 0,
                    "req_bytes": len(raw or b""),
                    "max_tokens": max_tokens if type(max_tokens) is int else None,
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": completion_tokens,
                    "cache_hit": cache_hit,
                    "cache_miss": cache_miss,
                    "cost_usd": cost,
                    "peak": peak,
                    "secs": time.monotonic() - started,
                }
                if budget_exhausted:
                    entry["budget_exhausted"] = True
                ledger.record(entry)
            self._respond(*response)

    return ThreadingHTTPServer(("127.0.0.1", port), Handler)


def serve(port: int, key: str, ledger: Ledger, budget_usd: float, *,
          no_think: bool = True, upstream: Upstream | None = None) -> None:
    with make_server(port, key, ledger, budget_usd, no_think=no_think, upstream=upstream) as server:
        server.serve_forever()
