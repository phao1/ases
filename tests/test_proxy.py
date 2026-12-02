import http.client
import io
import json
import socket
import threading
import urllib.error
import urllib.request
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from http.server import ThreadingHTTPServer
from queue import SimpleQueue
from socketserver import BaseServer
from types import SimpleNamespace

import pytest

from ases import config
from ases.gateway import proxy
from ases.gateway.client import BudgetExhausted, ContextOverflow, LLMError, ProxyClient
from ases.gateway.proxy import Upstream, make_server
from ases.ledger import Ledger

_SERVER_TOKEN = "test-proxy-token"
_MODEL = "deepseek-flash"
_MESSAGES = [{"role": "user", "content": "hello"}]


@pytest.fixture(autouse=True)
def local_http_transport(monkeypatch):
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    try:
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
        return
    except PermissionError:
        pass

    # Keep the HTTP client and handler in the test when the sandbox forbids sockets.
    requests = SimpleQueue()
    server = None

    class InProcessHTTPServer(ThreadingHTTPServer):
        server_port = 1

        def __init__(self, address, handler) -> None:
            nonlocal server
            assert address == ("127.0.0.1", 0)
            BaseServer.__init__(self, address, handler)
            server = self

        def serve_forever(self, poll_interval=0.5) -> None:
            while (job := requests.get()) is not None:
                job()

        def shutdown(self) -> None:
            requests.put(None)

        def server_close(self) -> None:
            pass

    def connect(client: http.client.HTTPConnection) -> None:
        assert server is not None and (client.host, client.port) == ("127.0.0.1", server.server_port)
        request = io.BytesIO()

        def receive(mode: str) -> io.BytesIO:
            response = io.BytesIO()
            result = Future()
            handler_socket = SimpleNamespace(
                makefile=lambda *_: io.BytesIO(request.getvalue()), sendall=response.write,
            )

            def handle() -> None:
                try:
                    server.finish_request(handler_socket, server.server_address)
                except Exception as exc:
                    result.set_exception(exc)
                else:
                    result.set_result(response.getvalue())

            requests.put(handle)
            return io.BytesIO(result.result(timeout=client.timeout))

        client.sock = SimpleNamespace(sendall=request.write, makefile=receive, close=request.close)

    monkeypatch.setattr(proxy, "ThreadingHTTPServer", InProcessHTTPServer)
    monkeypatch.setattr(http.client.HTTPConnection, "connect", connect)


@contextmanager
def _running(ledger: Ledger, upstream: Upstream, *, budget: float = 10, no_think: bool = True):
    with make_server(0, _SERVER_TOKEN, ledger, budget, no_think=no_think, upstream=upstream) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            yield server.server_port
        finally:
            server.shutdown()
            thread.join()


def _reply(**usage):
    body = json.dumps({
        "choices": [{"message": {"content": "ok"}}],
        "usage": usage,
    }, indent=2).encode()
    return 200, [("Content-Type", "application/json")], body


def _client(port):
    return ProxyClient(model=_MODEL, port=port, timeout_s=2)


def test_chat_rewrite_and_usage_accounting(tmp_path, monkeypatch):
    ledger = Ledger(tmp_path / "ledger.jsonl")
    monkeypatch.setattr(config, "is_peak", lambda: True)
    calls = []

    def upstream(method, path, body, headers):
        calls.append((method, path, body, headers))
        return _reply(prompt_tokens=150, completion_tokens=20,
                      prompt_cache_hit_tokens=25, prompt_cache_miss_tokens=125)

    with _running(ledger, upstream) as port:
        result = _client(port).chat(_MESSAGES, run_id="test-run", window=500, max_tokens=50)

    assert result.text == "ok"
    method, path, body, headers = calls[0]
    assert (method, path) == ("POST", "/v1/chat/completions")
    assert headers["Authorization"] == f"Bearer {_SERVER_TOKEN}"
    assert headers["Content-Length"] == str(len(body))
    assert json.loads(body)["thinking"] == {"type": "disabled"}

    entry, = ledger.entries()
    assert entry.keys() == {
        "ts", "run_id", "window", "model", "status", "rejected", "n_msgs", "n_tools",
        "req_bytes", "max_tokens", "prompt_tokens", "completion_tokens", "cache_hit",
        "cache_miss", "cost_usd", "peak", "secs",
    }
    assert (entry["run_id"], entry["window"], entry["model"]) == ("test-run", 500, _MODEL)
    assert (entry["status"], entry["rejected"], entry["n_msgs"], entry["n_tools"]) == (200, False, 1, 0)
    assert (entry["req_bytes"], entry["max_tokens"]) == (len(body), 50)
    assert (entry["prompt_tokens"], entry["completion_tokens"]) == (150, 20)
    assert (entry["cache_hit"], entry["cache_miss"], entry["peak"]) == (25, 125, True)
    assert entry["cost_usd"] == config.cost_usd(_MODEL, 25, 125, 20, peak=True)


def test_over_window_response_is_discarded_and_charged(tmp_path, monkeypatch):
    ledger = Ledger(tmp_path / "ledger.jsonl")
    monkeypatch.setattr(config, "is_peak", lambda: False)

    def upstream(method, path, body, headers):
        return _reply(prompt_tokens=101, completion_tokens=10)

    with _running(ledger, upstream) as port:
        with pytest.raises(ContextOverflow) as exc:
            _client(port).chat(_MESSAGES, run_id="over", window=100)

    assert json.loads(str(exc.value))["error"] == {
        "message": "This model's maximum context length is 100 tokens. "
                   "However, you requested 111 tokens in the messages. "
                   "Please reduce the length of the messages.",
        "type": "invalid_request_error",
        "code": "context_length_exceeded",
    }
    entry, = ledger.entries("over")
    assert entry["rejected"] is True
    assert entry["status"] == 400
    assert (entry["cache_hit"], entry["cache_miss"]) == (0, 101)
    assert entry["cost_usd"] == config.cost_usd(_MODEL, 0, 101, 10, peak=False)


def test_budget_breaker_blocks_post_and_get_without_forwarding(tmp_path, monkeypatch):
    ledger = Ledger(tmp_path / "ledger.jsonl")
    monkeypatch.setattr(config, "is_peak", lambda: False)
    budget = config.cost_usd(_MODEL, 0, 100, 10, peak=False)
    calls = []

    def upstream(method, path, body, headers):
        calls.append(method)
        return _reply(prompt_tokens=100, completion_tokens=10)

    with _running(ledger, upstream, budget=budget) as port:
        client = _client(port)
        assert client.chat(_MESSAGES, run_id="allowed", window=200).text == "ok"
        with pytest.raises(BudgetExhausted) as exc:
            client.chat(_MESSAGES, run_id="blocked", window=200)
        with pytest.raises(urllib.error.HTTPError) as get_exc:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/v1/models", timeout=2)
        with get_exc.value as response:
            assert response.code == 429
            assert json.load(response) == json.loads(str(exc.value))

    assert json.loads(str(exc.value))["error"] == {
        "message": "ASES budget exhausted", "type": "budget_exhausted", "code": "budget_exhausted",
    }
    assert calls == ["POST"]
    _, post, get = ledger.entries()
    assert (post["run_id"], get["run_id"]) == ("blocked", "default")
    for entry in (post, get):
        assert entry["status"] == 429
        assert entry["budget_exhausted"] is True
        assert entry["cost_usd"] == 0
    assert ledger.total_cost() == budget


def test_streaming_uses_last_valid_usage_and_repairs_headers(tmp_path):
    ledger = Ledger(tmp_path / "ledger.jsonl")
    sse = (
        b'data: {"usage": {"prompt_tokens": 999}}\n\n'
        b'data: {"usage": {"prompt_tokens": 30, "completion_tokens": 9}}\n\n'
        b'data: {"usage": null}\n\n'
        b'data: [DONE]\n\n'
    )
    calls = []

    def upstream(method, path, body, headers):
        calls.append((json.loads(body), headers))
        return 200, [
            ("Content-Type", "text/event-stream"), ("Content-Length", "0"),
            ("Transfer-Encoding", "chunked"), ("Content-Encoding", "identity"),
            ("Connection", "keep-alive, X-Connection-Metadata"), ("X-Connection-Metadata", "drop"),
        ], sse

    with _running(ledger, upstream) as port:
        request = urllib.request.Request(
            f"http://127.0.0.1:{port}/r/stream/w/50/v1/chat/completions",
            data=json.dumps({
                "messages": _MESSAGES, "tools": [{"type": "function"}], "stream": True,
                "max_completion_tokens": 10,
                "stream_options": {"include_usage": False, "include_obfuscation": False},
            }).encode(),
            headers={"Authorization": "Bearer caller-token", "Accept-Encoding": "gzip"},
        )
        with urllib.request.urlopen(request, timeout=2) as response:
            assert response.read() == sse
            assert response.headers["Content-Type"] == "text/event-stream"
            assert response.headers.get_all("Content-Length") == [str(len(sse))]
            for header in ("Transfer-Encoding", "Content-Encoding", "Connection", "X-Connection-Metadata"):
                assert header not in response.headers

    body, headers = calls[0]
    assert body["stream_options"] == {"include_usage": True, "include_obfuscation": False}
    assert headers["Authorization"] == f"Bearer {_SERVER_TOKEN}"
    assert headers["Accept-Encoding"] == "identity"
    entry, = ledger.entries("stream")
    assert (entry["prompt_tokens"], entry["completion_tokens"]) == (30, 9)
    assert (entry["n_tools"], entry["max_tokens"]) == (1, 10)


def test_default_route_get_and_uncapped_post(tmp_path):
    ledger = Ledger(tmp_path / "ledger.jsonl")
    calls = []

    def upstream(method, path, body, headers):
        calls.append((method, path, body, headers["Authorization"]))
        if method == "GET":
            return 200, [("Content-Type", "application/json")], b'{"data": []}'
        return _reply(prompt_tokens=100_000)

    with _running(ledger, upstream, no_think=False) as port:
        base = f"http://127.0.0.1:{port}/v1"
        with urllib.request.urlopen(base + "/models?limit=1", timeout=2) as response:
            assert json.load(response) == {"data": []}
        body = json.dumps({"messages": _MESSAGES, "thinking": {"type": "enabled"}}).encode()
        with urllib.request.urlopen(base + "/chat/completions", data=body, timeout=2) as response:
            assert json.load(response)["usage"]["prompt_tokens"] == 100_000

    assert calls == [
        ("GET", "/v1/models?limit=1", None, f"Bearer {_SERVER_TOKEN}"),
        ("POST", "/v1/chat/completions", body, f"Bearer {_SERVER_TOKEN}"),
    ]
    entry, = ledger.entries()
    assert (entry["run_id"], entry["window"], entry["rejected"]) == ("default", 0, False)


def test_upstream_exception_does_not_expose_authorization(tmp_path, capsys):
    ledger = Ledger(tmp_path / "ledger.jsonl")

    def upstream(method, path, body, headers):
        raise OSError(headers["Authorization"])

    with _running(ledger, upstream) as port:
        with pytest.raises(LLMError, match="HTTP 502") as exc:
            _client(port).chat(_MESSAGES, run_id="unavailable", window=100)

    output = capsys.readouterr()
    assert _SERVER_TOKEN not in output.out + output.err + str(exc.value)
    entry, = ledger.entries("unavailable")
    assert (entry["status"], entry["cost_usd"]) == (502, 0.0)


@pytest.mark.parametrize("prior", [[{"cost_usd": 0.15}], [{}] * 60], ids=["cost", "calls"])
def test_c_run_fuse_is_local_to_task(tmp_path, prior):
    ledger = Ledger(tmp_path / "ledger.jsonl")
    for entry in prior:
        ledger.record({"run_id": "C-first", **entry})
    forwarded = []
    def upstream(method, path, body, headers):
        forwarded.append(path)
        return _reply(prompt_tokens=5)
    with _running(ledger, upstream) as port:
        llm = _client(port)
        with pytest.raises(BudgetExhausted):
            llm.chat(_MESSAGES, run_id="C-first", window=10000)
        llm.chat(_MESSAGES, run_id="C-second", window=10000)
    assert len(forwarded) == 1
    assert ledger.entries("C-first")[-1]["budget_exhausted"]


def test_window_counts_prompt_plus_completion(tmp_path):
    ledger = Ledger(tmp_path / "ledger.jsonl")
    with _running(ledger, lambda *a: _reply(prompt_tokens=95, completion_tokens=5)) as port:
        assert _client(port).chat(_MESSAGES, run_id="fits", window=100).text == "ok"
        with pytest.raises(ContextOverflow):
            _client(port).chat(_MESSAGES, run_id="over", window=99)
    assert Ledger(tmp_path / "ledger.jsonl").summary("fits")["max_delivered_tokens"] == 100
    assert ledger.summary("over")["max_delivered_tokens"] == 0


def test_gross_overflow_is_refused_before_upstream(tmp_path):
    ledger = Ledger(tmp_path / "ledger.jsonl")
    forwarded = []
    def upstream(*args):
        forwarded.append(args)
        return _reply(prompt_tokens=1)
    huge = [{"role": "user", "content": "word " * 5000}]  # >= 2500 tokens by any tokenizer
    with _running(ledger, upstream) as port:
        with pytest.raises(ContextOverflow):
            _client(port).chat(huge, run_id="huge", window=1000)
    assert forwarded == []
    entry, = ledger.entries("huge")
    assert entry["pre_rejected"] and entry["rejected"] and entry["cost_usd"] == 0


def test_missing_usage_is_flagged_unmetered(tmp_path):
    ledger = Ledger(tmp_path / "ledger.jsonl")
    with _running(ledger, lambda *a: _reply()) as port:
        _client(port).chat(_MESSAGES, run_id="nousage", window=1000)
    assert ledger.summary("nousage")["unmetered"] == 1


def test_c_fuse_counts_sub_runs_of_the_same_task(tmp_path):
    ledger = Ledger(tmp_path / "ledger.jsonl")
    ledger.record({"run_id": "C-t-r0.w1", "cost_usd": 0.15})
    with _running(ledger, lambda *a: _reply(prompt_tokens=5)) as port:
        with pytest.raises(BudgetExhausted):
            _client(port).chat(_MESSAGES, run_id="C-t-r0", window=1000)
        with pytest.raises(BudgetExhausted):
            _client(port).chat(_MESSAGES, run_id="C-t-r0.expert", window=1000)
        assert _client(port).chat(_MESSAGES, run_id="C1-t-r0", window=1000).text == "ok"


def test_scaled_fuse_admits_parallel_calls_and_counts_pending_slots(tmp_path, monkeypatch):
    monkeypatch.setenv("ASES_C_RUN_CALLS", "60")
    monkeypatch.setenv("ASES_C_RUN_USD", ".15")
    monkeypatch.setattr(proxy, "ThreadingHTTPServer", lambda address, handler: handler)
    ledger = Ledger(tmp_path / "ledger.jsonl")
    run_id = "C-t.variant-r0"
    ledger.set_run_caps(run_id, (130, .6))
    ledger.record({"run_id": run_id, "cost_usd": .3})
    for _ in range(127):
        ledger.record({"run_id": run_id + ".expert"})

    entered = threading.Barrier(3)
    release = threading.Event()

    def upstream(*args):
        entered.wait(timeout=5)
        assert release.wait(timeout=5)
        return _reply(prompt_tokens=10)

    handler = make_server(0, _SERVER_TOKEN, Ledger(ledger.path), 10, upstream=upstream)
    body = json.dumps({"messages": _MESSAGES}).encode()

    def call(role: str) -> bytes:
        request = (f"POST /r/{run_id}.{role}/w/10000/v1/chat/completions HTTP/1.0\r\n"
                   f"Content-Length: {len(body)}\r\n\r\n").encode() + body
        response = io.BytesIO()
        sock = SimpleNamespace(makefile=lambda *_: io.BytesIO(request), sendall=response.write)
        handler(sock, ("127.0.0.1", 0), None)
        return response.getvalue().splitlines()[0]

    with ThreadPoolExecutor(max_workers=2) as pool:
        expert = pool.submit(call, "expert")
        lead = pool.submit(call, "lead")
        try:
            entered.wait(timeout=5)
            assert call("expert").split()[1] == b"429"
        finally:
            release.set()
        assert expert.result().split()[1] == lead.result().split()[1] == b"200"
    entries = ledger.entries(run_id, family=True)
    assert len(entries) == 131 and sum(e.get("budget_exhausted", False) for e in entries) == 1
