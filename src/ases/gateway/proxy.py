"""Loopback gateway that meters upstream calls and enforces per-request windows."""

import http.client
import json
import re
import time
from _thread import LockType
from collections import defaultdict
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager, nullcontext
from threading import Condition, Event, Lock
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlsplit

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


def _request_upstream(connection: http.client.HTTPConnection, method: str, path: str,
                      body: bytes | None, headers: dict) -> _Response:
    try:
        connection.request(method, path, body=body, headers=headers)
        response = connection.getresponse()
        return response.status, response.getheaders(), response.read()
    finally:
        connection.close()


def _https_upstream(method: str, path: str, body: bytes | None, headers: dict) -> _Response:
    connection = http.client.HTTPSConnection(config.UPSTREAM_HOST, timeout=600)
    return _request_upstream(connection, method, path, body, headers)


def _url_upstream(url: str) -> Upstream:
    base = urlsplit(url)
    host, port = base.hostname, base.port
    if (base.scheme not in {"http", "https"} or not host or base.username is not None
            or base.query or base.fragment):
        raise ValueError("Expected an HTTP or HTTPS upstream base URL with an optional path")
    connection_type = http.client.HTTPSConnection if base.scheme == "https" else http.client.HTTPConnection
    prefix = base.path.rstrip("/")

    def forward(method: str, path: str, body: bytes | None, headers: dict) -> _Response:
        connection = connection_type(host, port, timeout=600)
        return _request_upstream(connection, method, prefix + path.removeprefix("/v1"), body, headers)

    return forward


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


# No tokenizer covers more than this many request bytes per token (long whitespace runs are the
# worst case), so bytes / this is a safe lower bound used to refuse gross overflows before any
# upstream cost is incurred. The exact check uses the upstream usage afterwards.
_MAX_BYTES_PER_TOKEN = 10
_FUSED_GROUPS = {"C", "C1", "R"}
_TASK_FAMILY = re.compile(r"((?:C1?|R)-.+-r[0-9]+)(?:\.[A-Za-z0-9_]+)?")


def _family(run_id: str) -> str:
    """Parent task run of a sub-run (`C-t1-r0.w2` -> `C-t1-r0`)."""
    match = _TASK_FAMILY.fullmatch(run_id)
    return match[1] if match else run_id.split(".", 1)[0]


def _fused(run_id: str) -> bool:
    return _family(run_id).split("-", 1)[0] in _FUSED_GROUPS


def _overflow(window: int, tokens: int) -> _Response:
    message = (
        f"This model's maximum context length is {window} tokens. "
        f"However, you requested {tokens} tokens in the messages. "
        "Please reduce the length of the messages."
    )
    return _error(400, message, "invalid_request_error", "context_length_exceeded")


def _error(status: int, message: str, kind: str, code: str) -> _Response:
    body = json.dumps({"error": {"message": message, "type": kind, "code": code}}).encode()
    return status, [("Content-Type", "application/json")], body


class _SpendLimit:
    """Reserve a request's upper-bound charge until its actual usage has been recorded."""

    def __init__(self, ledger: Ledger, budget: float, cancelled: Event | None) -> None:
        self.ledger, self.budget, self.cancelled = ledger, budget, cancelled
        self.changed = Condition()
        self.holds: dict[object, float] = {}
        self.exhausted = False

    @contextmanager
    def reserve(self, maximum: float) -> Iterator[str]:
        ticket = object()
        denial = ""
        with self.changed:
            while True:
                if self.cancelled is not None and self.cancelled.is_set():
                    denial = "cancelled"
                    break
                remaining = self.budget - self.ledger.total_cost()
                if self.exhausted or remaining <= 0 or maximum > remaining:
                    self.exhausted = True
                    denial = "budget"
                    break
                if maximum + sum(self.holds.values()) <= remaining:
                    self.holds[ticket] = maximum
                    break
                self.changed.wait(0.1)
        try:
            yield denial
        finally:
            with self.changed:
                self.holds.pop(ticket, None)
                self.changed.notify_all()


def _maximum_charge(raw: bytes, request: dict) -> float:
    # Charge at peak and assume no cache hit. The serialized input bounds the text bytes;
    # reserve additional framing for the provider's chat template and tool definitions.
    frames = sum(len(value) for key in ("messages", "tools") if isinstance(value := request.get(key), list))
    input_tokens = len(raw) + 256 * (frames + 1)
    return config.cost_usd(config.MODEL, 0, input_tokens, request["max_tokens"], peak=True)


def make_server(port: int, key: str, ledger: Ledger, budget_usd: float, *,
                no_think: bool = True, upstream: Upstream | None = None,
                upstream_base_url: str | None = None, job_windows: Mapping[str, int] | None = None,
                cancelled: Event | None = None, on_call: Callable[[dict], None] | None = None
                ) -> ThreadingHTTPServer:
    if upstream_base_url is not None:
        if upstream is not None:
            raise ValueError("Specify one upstream transport")
        upstream = _url_upstream(upstream_base_url)
    forward = _https_upstream if upstream is None else upstream

    per_run_locks = defaultdict(Lock)
    in_flight: dict[str, int] = defaultdict(int)
    locks_guard = Lock()
    limits = config.Budget()
    spend_limit = _SpendLimit(ledger, budget_usd, cancelled) if job_windows is not None else None

    @contextmanager
    def budget_slot(family: str, caps: tuple[int, float] | None, parallel_lock: LockType | None, post: bool
                    ) -> Iterator[tuple[bool, list[dict]]]:
        recorded: list[dict] = []
        with parallel_lock or nullcontext():
            exhausted = ledger.total_cost() >= budget_usd
            if not exhausted and family:
                usage = ledger.summary(family, family=True, since=ledger.attempt_start(family))
                calls, usd = caps if caps is not None else limits.c_task_caps(0)
                exhausted = (usage["n_calls"] + in_flight[family] >= calls
                             or usage["cost_usd"] >= usd)
            reserved = parallel_lock is not None and post and not exhausted
            if reserved:
                in_flight[family] += 1
        try:
            yield exhausted, recorded
        finally:
            # Count an admitted parallel call until its usage is in the ledger.
            with parallel_lock or nullcontext():
                if reserved:
                    in_flight[family] -= 1
                for entry in recorded:
                    ledger.record(entry)
                    if on_call is not None:
                        on_call(entry)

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
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass  # The agent went away (e.g. its container was killed at the timeout).

        def _handle_request(self) -> None:
            route = _route(self.path)
            if route is None:
                self._respond(*_error(404, "Unknown gateway route", "invalid_request_error", "not_found"))
                return
            run_id, window, path = route
            if job_windows is not None and (window != job_windows.get(_family(run_id))
                                            or path != "/v1/chat/completions" or self.command != "POST"):
                self._respond(*_error(404, "Unknown comparison route", "invalid_request_error", "not_found"))
                return
            if _fused(run_id):
                family = _family(run_id)
                with locks_guard:
                    lock = per_run_locks[family]
                caps = ledger.run_caps(family)
                if caps is not None:
                    self._forward(run_id, window, path, family=family, caps=caps, parallel_lock=lock)
                else:
                    # Keep the serial check/charge transaction for existing runs.
                    with lock:
                        self._forward(run_id, window, path, family=family)
            else:
                self._forward(run_id, window, path)

        def _forward(self, run_id: str, window: int, path: str, *, family: str = "",
                     caps: tuple[int, float] | None = None, parallel_lock: LockType | None = None) -> None:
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
            maximum = None
            if spend_limit is not None and not invalid_body:
                if not isinstance(request.get("messages"), list):
                    invalid_body = True
                else:
                    output = request.pop("max_completion_tokens", request.get("max_tokens"))
                    request["max_tokens"] = min(output, window) if type(output) is int and output > 0 else min(4096, window)
                    request["model"] = config.MODEL
                    request.pop("n", None)  # All comparison groups request one completion.
                    raw = json.dumps(request, ensure_ascii=False).encode("utf-8", errors="backslashreplace")
                    if len(raw) // _MAX_BYTES_PER_TOKEN <= window:
                        maximum = _maximum_charge(raw, request)

            reservation = spend_limit.reserve(maximum) if spend_limit is not None and maximum is not None else nullcontext("")
            with reservation as denial, budget_slot(family, caps, parallel_lock, post) as (exhausted, recorded):
                response, entry = self._meter(run_id, window, path, ts, started, raw, request,
                                              invalid_body, exhausted or denial == "budget", denial == "cancelled")
                if entry is not None:
                    if spend_limit is not None and entry.get("budget_exhausted"):
                        entry["budget_scope"] = "job" if denial == "budget" or ledger.total_cost() >= budget_usd else "task"
                    if maximum is not None and entry.get("unmetered"):
                        entry.update(cost_usd=maximum, cost_estimated=True)
                    recorded.append(entry)
            self._respond(*response)

        def _meter(self, run_id: str, window: int, path: str, ts: float, started: float,
                   raw: bytes | None, request: dict, invalid_body: bool,
                   budget_exhausted: bool, was_cancelled: bool = False) -> tuple[_Response, dict | None]:
            post = self.command == "POST"
            lower_bound = len(raw or b"") // _MAX_BYTES_PER_TOKEN
            pre_rejected = post and 0 < window < lower_bound
            if was_cancelled:
                response = _error(409, "Comparison cancelled", "cancelled", "cancelled")
            elif budget_exhausted:
                response = _error(429, "ASES budget exhausted", "budget_exhausted", "budget_exhausted")
            elif invalid_body:
                response = _error(400, "Invalid request body", "invalid_request_error", "invalid_body")
            elif pre_rejected:
                response = _overflow(window, lower_bound)
            else:
                response = self._call_upstream(path, raw)

            # Buffer the entire response so even SSE can be rejected before any bytes reach the client.
            usage = _response_usage(response[2])
            prompt_tokens = _token_count(usage, "prompt_tokens")
            used = prompt_tokens + _token_count(usage, "completion_tokens")
            # Window invariant: everything the model holds (input + generated output) fits in W.
            rejected = pre_rejected or 0 < window < used
            if rejected and not pre_rejected:
                response = _overflow(window, used)
            unmetered = post and 200 <= response[0] < 300 and (not usage or spend_limit is not None and any(
                _token_count(usage, field, -1) < 0 for field in ("prompt_tokens", "completion_tokens")))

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
                if budget_exhausted and not was_cancelled:
                    entry["budget_exhausted"] = True
                if pre_rejected:
                    entry["pre_rejected"] = True
                if unmetered:
                    entry["unmetered"] = True
                return response, entry
            return response, None

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    if spend_limit is not None:
        server.daemon_threads = False  # Finish accounting for admitted calls on cancellation.
    return server


def serve(port: int, key: str, ledger: Ledger, budget_usd: float, *,
          no_think: bool = True, upstream: Upstream | None = None) -> None:
    with make_server(port, key, ledger, budget_usd, no_think=no_think, upstream=upstream) as server:
        server.serve_forever()
