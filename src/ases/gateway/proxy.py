"""Loopback gateway that meters upstream calls and enforces per-request windows."""

import http.client
import json
import re
import ssl
import time
from _thread import LockType
from collections import defaultdict
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from datetime import timezone
from email.utils import parsedate_to_datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import BoundedSemaphore, Condition, Event, Lock
from urllib.parse import unquote

from ases import config
from ases.gateway.chat import (
    BUDGET_EXHAUSTED_MESSAGE, budget_error, completion_from_sse, context_error, encode_request, estimate_completion,
    estimate_prompt, json_object, profile_request, reply_truncated, response_usage, token_count, usable_usage,
)
from ases.gateway.output import (
    ACTIVE, PRODUCER_HEADER, REQUEST_HEADER, OutputMeter, expert_call, prefix_manifest, reasoning_limit,
)
from ases.ledger import Ledger
from ases.models import ModelProfile, parse_base_url
from ases.privacy import SecretRedactor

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
        response_headers = response.getheaders()
        meter = ACTIVE.get()
        streaming = any(k.lower() == "content-type" and "text/event-stream" in v.lower()
                        for k, v in response_headers)
        if (meter and 200 <= response.status < 300 and hasattr(response, "readline")
                and (streaming or json_object(body or b"").get("stream"))):
            try:
                return response.status, response_headers, meter.read_sse(response)
            finally:
                if hasattr(response, "close"):
                    response.close()
        return response.status, response_headers, response.read()
    finally:
        connection.close()


def _https_upstream(method: str, path: str, body: bytes | None, headers: dict) -> _Response:
    meter = ACTIVE.get()
    connection = http.client.HTTPSConnection(config.UPSTREAM_HOST, timeout=180 if meter and meter.expert else 600)
    return _request_upstream(connection, method, path, body, headers)


def _url_upstream(url: str, profile: ModelProfile | None = None) -> Upstream:
    base = parse_base_url(url)
    host, port = base.hostname, base.port
    connection_type = http.client.HTTPSConnection if base.scheme == "https" else http.client.HTTPConnection
    prefix = base.path.rstrip("/")
    options = {"timeout": profile.timeout_s if profile is not None else 600}
    if base.scheme == "https" and profile is not None:
        if not profile.verify_tls:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE
            options["context"] = context
        elif profile.ca_file is not None:
            try:
                context = ssl.create_default_context()
                context.load_verify_locations(cafile=str(profile.ca_file))
            except (OSError, ValueError):
                raise ValueError(f"Model profile {profile.name!r}: unable to load ca_file") from None
            options["context"] = context

    def forward(method: str, path: str, body: bytes | None, headers: dict) -> _Response:
        meter = ACTIVE.get()
        settings = dict(options)
        if meter and meter.expert:
            settings["timeout"] = min(180, settings["timeout"])
        connection = connection_type(host, port, **settings)
        return _request_upstream(connection, method, prefix + path.removeprefix("/v1"), body, headers)

    return forward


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


# No tokenizer covers more than this many request bytes per token (long whitespace runs are the
# worst case), so bytes / this is a safe lower bound used to refuse gross overflows before any
# upstream cost is incurred. The exact check uses the upstream usage afterwards.
_MAX_BYTES_PER_TOKEN = 10
_FUSED_GROUPS = {"C", "C1", "R"}
_TASK_FAMILY = re.compile(r"((?:A|B0?|C1?|R)-.+-r[0-9]+)(?:\.[A-Za-z0-9_]+)?")
_RETRY_STATUSES = {429, 502, 503, 504}
_PRIVATE_REQUEST_HEADERS = _HOP_HEADERS | {"authorization", "host", "accept-encoding",
                                        REQUEST_HEADER.lower(), PRODUCER_HEADER.lower()}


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


def _cancelled_response() -> _Response:
    return _error(409, "Comparison cancelled", "cancelled", "cancelled")


def _retry_delay(headers: list[tuple[str, str]], retry: int) -> float:
    value = next((value for name, value in headers if name.lower() == "retry-after"), "")
    try:
        after = float(value)
    except ValueError:
        try:
            date = parsedate_to_datetime(value)
            if date.tzinfo is None:
                date = date.replace(tzinfo=timezone.utc)
            after = date.timestamp() - time.time()
        except (ValueError, OverflowError, OSError):
            after = 0
    return min(60, max(2 ** min(retry, 6), after))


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


def _maximum_charge(raw: bytes, request: dict, model: str, output: int,
                    profile: ModelProfile | None) -> float:
    # Charge at peak and assume no cache hit. The serialized input bounds the text bytes;
    # reserve additional framing for the provider's chat template and tool definitions.
    frames = sum(len(value) for key in ("messages", "tools") if isinstance(value := request.get(key), list))
    input_tokens = len(raw) + 256 * (frames + 1)
    if profile is None:
        return config.cost_usd(model, 0, input_tokens, output, peak=True)
    if profile.price_cache_hit > profile.price_input:
        return profile.cost_usd(input_tokens, 0, output, peak=True)
    return profile.cost_usd(0, input_tokens, output, peak=True)


@dataclass(frozen=True)
class _Request:
    body: bytes | None
    fields: dict
    model: str | None
    max_tokens: int | None
    estimated_prompt: int
    preflight_tokens: int
    invalid: bool
    streaming: bool


def make_server(port: int, key: str | None, ledger: Ledger, budget_usd: float, *,
                no_think: bool = True, upstream: Upstream | None = None,
                upstream_base_url: str | None = None, job_windows: Mapping[str, int] | None = None,
                cancelled: Event | None = None, on_call: Callable[[dict], None] | None = None,
                profile: ModelProfile | None = None, estimate_unmetered: bool = False,
                redactor: SecretRedactor | None = None, reply_redactor: SecretRedactor | None = None,
                ) -> ThreadingHTTPServer:
    if upstream_base_url is not None:
        if upstream is not None:
            raise ValueError("Specify one upstream transport")
        upstream = _url_upstream(upstream_base_url, profile)
    elif upstream is None and profile is not None:
        upstream = _url_upstream(profile.base_url, profile)
    forward = _https_upstream if upstream is None else upstream
    if not key and profile is not None:
        key = profile.read_key()
    extra_headers = profile.headers() if profile is not None else {}
    overrides = {name.lower(): (name, value) for name, value in extra_headers.items()
                 if name.lower() not in _PRIVATE_REQUEST_HEADERS}
    endpoint = upstream_base_url or (profile.base_url if profile is not None else None)
    redact = redactor or SecretRedactor(key, base_url=endpoint, header_values=extra_headers.values())
    redact_secrets = reply_redactor or SecretRedactor(key, header_values=extra_headers.values())
    custom = profile is not None and not profile.builtin
    max_retries = profile.max_retries if custom else 0
    slots = BoundedSemaphore(profile.max_concurrency) if profile is not None and profile.max_concurrency else None
    without_json = Event()

    per_run_locks = defaultdict(Lock)
    in_flight: dict[str, int] = defaultdict(int)
    locks_guard = Lock()
    limits = config.Budget()
    job = job_windows is not None
    job_priced = profile.has_price if profile is not None else config.MODEL in config.PRICING
    spend_limit = _SpendLimit(ledger, budget_usd, cancelled) if job and job_priced else None

    def stopped() -> bool:
        return cancelled is not None and cancelled.is_set()

    @contextmanager
    def upstream_slot() -> Iterator[bool]:
        if slots is None:
            yield not stopped()
            return
        while not stopped():
            if slots.acquire(timeout=0.1):
                try:
                    yield not stopped()
                finally:
                    slots.release()
                return
        yield False

    @contextmanager
    def budget_slot(family: str, caps: tuple[int, float | None] | None, parallel_lock: LockType | None,
                    post: bool, priced: bool,
                    ) -> Iterator[tuple[bool, list[dict]]]:
        recorded: list[dict] = []
        with parallel_lock or nullcontext():
            exhausted = priced and ledger.total_cost() >= budget_usd
            if not exhausted and family:
                usage = ledger.summary(family, family=True, since=ledger.attempt_start(family))
                calls, usd = caps if caps is not None else limits.c_task_caps(0)
                exhausted = (usage["n_calls"] + in_flight[family] >= calls
                             or priced and usd is not None and usage["cost_usd"] >= usd)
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

        def _send_upstream(self, path: str, body: bytes | None) -> _Response:
            headers = {
                name: value for name, value in _headers_to_forward(list(self.headers.items()))
                if name.lower() not in _PRIVATE_REQUEST_HEADERS and name.lower() not in overrides
            }
            headers.update(overrides.values())
            if key:
                headers["Authorization"] = f"Bearer {key}"
            headers["Accept-Encoding"] = "identity"
            if body is not None:
                headers["Content-Length"] = str(len(body))
            try:
                return forward(self.command, path, body, headers)
            except Exception:
                # Upstream exceptions can contain request headers.
                return _error(502, "ASES upstream request failed", "upstream_error", "upstream_error")

        def _call_upstream(self, path: str, body: bytes | None,
                           request: dict) -> tuple[_Response, bytes | None, int, bool]:
            attempts = backoffs = 0
            dropped_json = False
            meter = ACTIVE.get()
            retries = min(1, max_retries) if meter and meter.expert else max_retries
            while True:
                with upstream_slot() as admitted:
                    if not admitted:
                        return _cancelled_response(), body, max(0, attempts - 1), dropped_json
                    if custom and without_json.is_set() and "response_format" in request:
                        request.pop("response_format")
                        body = encode_request(request)
                        dropped_json = True
                    response = self._send_upstream(path, body)
                    attempts += 1
                status, headers, payload = response
                if custom and status == 400 and "response_format" in request and b"response_format" in payload.lower():
                    without_json.set()
                    continue
                if (status not in _RETRY_STATUSES or backoffs == retries or budget_error(status, payload)
                        or meter and meter.interrupted):
                    return response, body, attempts - 1, dropped_json
                delay = _retry_delay(headers, backoffs)
                backoffs += 1
                if cancelled is None:
                    time.sleep(delay)
                elif cancelled.wait(delay):
                    return _cancelled_response(), body, attempts - 1, dropped_json

        def _respond(self, status: int, headers: list[tuple[str, str]], body: bytes) -> None:
            self.send_response_only(status)
            for name, value in _headers_to_forward(headers):
                self.send_header(name, redact.text(value))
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
            if profile is not None and window > profile.context_window:
                self._respond(*_overflow(profile.context_window, window))
                return
            if custom and not window:
                window = profile.context_window
            if _fused(run_id):
                family = _family(run_id)
                with locks_guard:
                    lock = per_run_locks[family]
                caps = ledger.run_caps(family)
                if caps is not None or custom:
                    self._forward(run_id, window, path, family=family, caps=caps, parallel_lock=lock)
                else:
                    # Keep the serial check/charge transaction for existing runs.
                    with lock:
                        self._forward(run_id, window, path, family=family)
            else:
                self._forward(run_id, window, path)

        def _prepare_request(self, window: int, *, expert: bool) -> _Request:
            raw = None
            invalid_body = False
            if self.command == "POST":
                try:
                    raw = self._read_body()
                except (OSError, ValueError, OverflowError):
                    invalid_body = True

            request = json_object(raw) if raw else {}
            streaming = request.get("stream") is True
            # A non-streaming expert client still benefits from early upstream termination.
            if expert and "messages" in request and not (profile and "stream" in profile.drop_params):
                request["stream"] = True
            prompt_estimate = 0
            if job and not isinstance(request.get("messages"), list):
                invalid_body = True
            if "messages" in request and custom:
                request, prompt_estimate = profile_request(request, profile, window, job=job)
                if no_think:
                    # Custom profiles bypass `_rewrite`; apply the same no_think policy here so
                    # `make_server(no_think=True)` (default, `ases serve` without `--think`) disables
                    # thinking for custom profiles exactly like the built-in profile.
                    request["thinking"] = {"type": "disabled"}
                raw = encode_request(request)
            else:
                changed_model = (profile is not None and "messages" in request and request.get("model") != profile.model)
                if changed_model:
                    request["model"] = profile.model
                raw = _rewrite(raw, request, no_think)
                if changed_model and not no_think and request.get("stream") is not True:
                    raw = json.dumps(request).encode()
                if job and not invalid_body:
                    output = request.pop("max_completion_tokens", request.get("max_tokens"))
                    request["max_tokens"] = min(output, window) if type(output) is int and output > 0 else min(4096, window)
                    request["model"] = config.MODEL if profile is None else profile.model
                    request.pop("n", None)  # All comparison groups request one completion.
                    raw = encode_request(request)
                if estimate_unmetered:
                    prompt_estimate = estimate_prompt(request)

            model = profile.model if profile is not None else request.get("model")
            max_tokens = request.get("max_tokens")
            if max_tokens is None:
                max_tokens = request.get("max_completion_tokens")
            pre_tokens = len(raw or b"") // _MAX_BYTES_PER_TOKEN
            if window and prompt_estimate >= window:
                pre_tokens = max(pre_tokens, prompt_estimate + 1)
            return _Request(raw, request, model if isinstance(model, str) else None,
                            max_tokens if type(max_tokens) is int else None, prompt_estimate, pre_tokens, invalid_body,
                            streaming)

        def _forward(self, run_id: str, window: int, path: str, *, family: str = "",
                     caps: tuple[int, float | None] | None = None, parallel_lock: LockType | None = None) -> None:
            ts = time.time()
            started = time.monotonic()
            post = self.command == "POST"
            request = self._prepare_request(window, expert=expert_call(run_id))
            priced_model = request.model if request.model is not None else config.MODEL
            priced = profile.has_price if profile is not None else priced_model in config.PRICING
            maximum = None
            if spend_limit is not None and not request.invalid and request.preflight_tokens <= window:
                maximum = _maximum_charge(request.body or b"", request.fields, priced_model,
                                          request.max_tokens or window, profile)

            reservation = spend_limit.reserve(maximum) if spend_limit is not None and maximum is not None else nullcontext("")
            with reservation as denial, budget_slot(family, caps, parallel_lock, post, priced) as (exhausted, recorded):
                response, entry = self._meter(run_id, window, path, ts, started, request,
                                              exhausted or denial == "budget")
                if entry is not None:
                    if job and entry.get("budget_exhausted"):
                        job_exhausted = denial == "budget" or priced and ledger.total_cost() >= budget_usd
                        entry["budget_scope"] = "job" if job_exhausted else "task"
                    if maximum is not None and entry.get("unmetered"):
                        entry.update(cost_usd=maximum, cost_estimated=True)
                    recorded.append(entry)
            status, headers, body = response
            # Provider errors can echo the endpoint. In a model reply, only credentials are replaced: a host
            # name can be ordinary text in the code that an agent is about to edit.
            hide = redact if status >= 400 else redact_secrets
            structured = (bool(json_object(body)) if status >= 400 else body.lstrip().startswith((b"{", b"[", b"data:")))
            body = hide.structured_bytes(body) if structured else hide.bytes(body)
            self._respond(status, headers, body)

        def _meter(self, run_id: str, window: int, path: str, ts: float, started: float,
                   request: _Request, budget_exhausted: bool) -> tuple[_Response, dict | None]:
            post = self.command == "POST"
            was_cancelled = stopped()
            pre_rejected = post and 0 < window < request.preflight_tokens
            raw = request.body
            retries, dropped_json = 0, False
            expert = expert_call(run_id)
            meter = OutputMeter(reasoning_limit(expert=expert), expert=expert)
            request_id = self.headers.get(REQUEST_HEADER, "")
            if not re.fullmatch("[a-f0-9]{32}", request_id):
                request_id = ""
            producer = self.headers.get(PRODUCER_HEADER, "")
            if not re.fullmatch("[a-zA-Z0-9:_.-]{1,96}", producer):
                producer = "expert" if meter.expert else "orchestrator"
            if was_cancelled:
                response = _cancelled_response()
            elif budget_exhausted:
                response = _error(429, BUDGET_EXHAUSTED_MESSAGE, "budget_exhausted", "budget_exhausted")
            elif request.invalid:
                response = _error(400, "Invalid request body", "invalid_request_error", "invalid_body")
            elif pre_rejected:
                response = _overflow(window, request.preflight_tokens)
            else:
                token = ACTIVE.set(meter if post and isinstance(request.fields.get("messages"), list) else None)
                try:
                    response, raw, retries, dropped_json = self._call_upstream(path, raw, request.fields)
                finally:
                    ACTIVE.reset(token)

            # Buffer the entire response so even SSE can be rejected before any bytes reach the client.
            status, _, payload = response
            usage = response_usage(payload)
            success = post and 200 <= status < 300
            if (success or meter.interrupted) and isinstance(request.fields.get("messages"), list):
                meter.finish(payload if success else b"")
            partial = meter.overflow or meter.interrupted
            if meter.interrupted:
                usage = meter.usage
            unmetered = ((success or partial)
                         and (not usage or (job or custom or estimate_unmetered or partial or expert) and not usable_usage(usage)))
            estimated = (custom or estimate_unmetered or partial or expert) and unmetered
            prompt_estimate = request.estimated_prompt
            if (partial or expert) and estimated and not prompt_estimate:
                prompt_estimate = estimate_prompt(request.fields)
            prompt_tokens = token_count(usage, "prompt_tokens", prompt_estimate if estimated else 0)
            completion_tokens = token_count(usage, "completion_tokens", -1)
            if completion_tokens < 0:
                completion_tokens = (meter.reasoning + meter.visible if partial else
                                     estimate_completion(payload) if estimated else 0)
            used = prompt_tokens + completion_tokens
            # Window invariant: everything the model holds (input + generated output) fits in W.
            upstream_overflow = custom and context_error(status, payload)
            rejected = pre_rejected or upstream_overflow or 0 < window < used
            if meter.interrupted:
                response = _error(502, "Incomplete upstream event stream", "upstream_error", "invalid_stream")
            elif meter.overflow:
                rejected = True
                response = _error(422, "Reasoning token limit exceeded", "reasoning_overflow", "reasoning_overflow")
            elif rejected and not pre_rejected:
                response = _overflow(window, max(window + 1, request.estimated_prompt + 1, used)
                                     if upstream_overflow else used)
            if (success and not partial and not rejected and not request.streaming
                    and (meter.expert or profile is not None and profile.stream_only)):
                if not json_object(payload):
                    completion = completion_from_sse(payload, usage)
                    if completion:
                        headers = [(name, value) for name, value in response[1] if name.lower() != "content-type"]
                        response = status, [*headers, ("Content-Type", "application/json")], encode_request(completion)
                    else:
                        response = _error(502, "Upstream stream did not contain a chat completion",
                                          "upstream_error", "invalid_stream")

            if post or budget_exhausted or retries:
                messages, tools = request.fields.get("messages"), request.fields.get("tools")
                cache_hit = token_count(usage, "prompt_cache_hit_tokens")
                cache_miss = token_count(usage, "prompt_cache_miss_tokens", prompt_tokens)
                if not {"prompt_cache_hit_tokens", "prompt_cache_miss_tokens"} & usage.keys():
                    if isinstance(details := usage.get("prompt_tokens_details"), dict):
                        cache_hit = min(prompt_tokens, token_count(details, "cached_tokens"))
                        cache_miss = prompt_tokens - cache_hit
                priced_model = request.model if request.model is not None else config.MODEL
                peak_pricing = profile.peak_pricing if profile is not None else priced_model in config.PRICING
                peak = peak_pricing and config.is_peak()
                if profile is not None:
                    cost = profile.cost_usd(cache_hit, cache_miss, completion_tokens, peak=peak)
                else:
                    cost = config.cost_usd(priced_model, cache_hit, cache_miss, completion_tokens, peak=peak)
                entry = {
                    "ts": ts,
                    "run_id": run_id,
                    "window": window,
                    "model": redact.text(request.model) if request.model is not None else None,
                    "status": response[0],
                    "rejected": rejected,
                    "n_msgs": len(messages) if isinstance(messages, list) else 0,
                    "n_tools": len(tools) if isinstance(tools, list) else 0,
                    "req_bytes": len(raw or b""),
                    "max_tokens": request.max_tokens,
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": completion_tokens,
                    "cache_hit": cache_hit,
                    "cache_miss": cache_miss,
                    "cost_usd": cost,
                    "peak": peak,
                    "secs": time.monotonic() - started,
                }
                if request_id:
                    entry["request_id"] = request_id
                if (request_id or meter.expert or meter.reasoning or meter.incremental or meter.interrupted
                        or payload.lstrip().startswith(b"data:") or _fused(run_id)) and isinstance(messages, list):
                    entry["context"] = meter.manifest(
                        ledger.path.parent, redact, request.fields, run_id, producer,
                        partial=partial or rejected or reply_truncated(payload))
                    entry["context"]["prefix"] = prefix_manifest(request.fields)
                    entry["context"]["output_cost_usd"] = (
                        profile.cost_usd(0, 0, completion_tokens, peak=peak) if profile is not None else
                        config.cost_usd(priced_model, 0, 0, completion_tokens, peak=peak))
                    entry["context"]["cache_reported"] = bool(
                        {"prompt_cache_hit_tokens", "prompt_cache_miss_tokens"} & usage.keys()
                        or isinstance(usage.get("prompt_tokens_details"), dict)
                        and "cached_tokens" in usage["prompt_tokens_details"])
                if written := token_count(usage, "cache_creation_input_tokens"):
                    entry["cache_write"] = min(written, cache_miss)
                if budget_exhausted and not was_cancelled:
                    entry["budget_exhausted"] = True
                elif status == 429:
                    entry["rate_limited"] = True
                if pre_rejected:
                    entry["pre_rejected"] = True
                if unmetered and (not rejected or estimated):
                    entry["unmetered"] = True
                if estimated:
                    entry["usage_estimated"] = True
                    priced = profile.has_price if profile is not None else priced_model in config.PRICING
                    if priced:
                        entry["cost_estimated"] = True
                if custom:
                    entry["retries"] = retries
                    if dropped_json:
                        entry["response_format_dropped"] = True
                if success and not rejected and reply_truncated(payload):
                    entry["reply_truncated"] = True
                return response, entry
            return response, None

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    if job:
        server.daemon_threads = False  # Finish accounting for admitted calls on cancellation.
    return server


def serve(port: int, key: str | None, ledger: Ledger, budget_usd: float, *,
          no_think: bool = True, upstream: Upstream | None = None, profile: ModelProfile | None = None) -> None:
    with make_server(port, key, ledger, budget_usd, no_think=no_think, upstream=upstream, profile=profile) as server:
        server.serve_forever()
