import json
import ssl
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from types import SimpleNamespace

import pytest

from ases import config, tokens
from ases.gateway import proxy
from ases.gateway.chat import estimate_prompt
from ases.gateway.client import BudgetExhausted, ContextOverflow, FakeClient, LLMError, ProxyClient, ReplyTruncated
from ases.ledger import Ledger
from ases.models import ModelProfile, builtin_profile
from ases.privacy import SecretRedactor

pytestmark = pytest.mark.usefixtures("loopback_http")
_BASE = "https://gateway.fixture.internal/v1"
_MESSAGES = [{"role": "user", "content": "Hello 你好"}]


def _profile(**fields):
    return ModelProfile("fixture", _BASE, "org/custom:model", 10_000, **fields)


def _reply(content="ok", *, usage=None, finish="stop", **message):
    data = {"choices": [{"message": {"content": content, **message}, "finish_reason": finish}]}
    if usage is not None:
        data["usage"] = usage
    return 200, [("Content-Type", "application/json")], json.dumps(data).encode()


def _measured():
    return _reply(usage={"prompt_tokens": 21, "completion_tokens": 3})


@contextmanager
def _gateway(ledger, profile=None, upstream=None, *, budget=1, key=None, **kwargs):
    with proxy.make_server(0, key, ledger, budget, profile=profile, upstream=upstream, **kwargs) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .01})
        thread.start()
        try:
            yield ProxyClient(profile.model if profile else "deepseek-flash", port=server.server_port, timeout_s=4)
        finally:
            server.shutdown()
            thread.join()


@pytest.mark.parametrize("stream,no_think", [(False, True), (True, True), (False, False)])
def test_builtin_wire_rewrite_and_accounting_are_unchanged(tmp_path, monkeypatch, stream, no_think):
    profile = builtin_profile(model="deepseek-flash", base_url="https://api.deepseek.com/v1")
    calls, entries = [], []
    monkeypatch.setattr(config, "is_peak", lambda: True)

    def upstream(*args):
        calls.append(args)
        return _measured()

    for selected in (None, profile):
        ledger = Ledger(tmp_path / str(len(entries)))
        with _gateway(ledger, selected, upstream, key="fixture-key", no_think=no_think) as client:
            client.request({"messages": _MESSAGES, "stream": stream, "max_tokens": 75,
                            "response_format": {"type": "json_object"}}, run_id="raw", window=500)
        entries.append({k: v for k, v in ledger.entries()[0].items() if k not in {"ts", "secs"}})
    assert calls[0] == calls[1]
    assert entries[0] == entries[1]
    assert entries[0]["cost_usd"] == config.cost_usd("deepseek-flash", 0, 21, 3, peak=True)
    expected = {"model": "deepseek-flash", "messages": _MESSAGES, "stream": stream, "max_tokens": 75,
                "response_format": {"type": "json_object"}}
    if no_think:
        expected["thinking"] = {"type": "disabled"}
    if stream:
        expected["stream_options"] = {"include_usage": True}
    assert calls[0][2] == json.dumps(expected).encode()


def test_formal_gateway_estimates_missing_usage_for_builtin_profile(tmp_path):
    profile = replace(builtin_profile(model="fixture-model", base_url=_BASE), api_key_env=None)
    ledger = Ledger(tmp_path / "ledger")
    fake = FakeClient(["answer from test fixture"])
    run_id, window = "B0-qa-r0", 400

    def upstream(method, path, body, headers):
        messages = json.loads(body)["messages"]
        return _reply(fake.chat(messages, run_id=run_id, window=window).text)

    with _gateway(ledger, profile, upstream, job_windows={run_id: window}, estimate_unmetered=True) as client:
        assert client.chat(_MESSAGES, run_id=run_id, window=window).text == "answer from test fixture"
    [entry] = ledger.entries()
    assert entry["unmetered"] and entry["usage_estimated"]
    assert entry["prompt_tokens"] == estimate_prompt({"messages": _MESSAGES}) and entry["completion_tokens"] > 0


def test_stream_only_profile_keeps_both_client_formats_and_meters_usage(tmp_path):
    ledger = Ledger(tmp_path / "ledger")
    usage = {"prompt_tokens": 80, "completion_tokens": 20}
    events = [
        {"id": "fixture-stream", "choices": [{"index": 0, "delta": {"role": "assistant", "content": "hel"}}]},
        {"choices": [{"index": 0, "delta": {"content": "lo", "tool_calls": [
            {"index": 0, "id": "call_fixture", "type": "function", "function": {"name": "read", "arguments": '{"path":'}},
        ]}}]},
        {"choices": [{"index": 0, "delta": {"tool_calls": [
            {"index": 0, "function": {"arguments": '"demo.py"}'}},
        ]}, "finish_reason": "tool_calls"}]},
        {"choices": [], "usage": usage},
    ]
    stream = b": ping\n\n" + b"".join(
        b"data: " + json.dumps(event).encode() + b"\n\n" for event in events
    ) + b"data: [DONE]\n\n"
    requests = []

    def upstream(method, path, body, headers):
        requests.append(json.loads(body))
        assert "Authorization" not in headers
        return 200, [("Content-Type", "text/event-stream")], stream

    with _gateway(ledger, _profile(stream_only=True, modalities=["text", "image"]), upstream) as client:
        completion = client.chat(_MESSAGES, run_id="json", window=500)
        assert completion.text == "hello" and completion.usage == usage
        [choice] = completion.raw["choices"]
        assert choice["finish_reason"] == "tool_calls"
        assert choice["message"]["tool_calls"] == [
            {"id": "call_fixture", "type": "function", "function": {"name": "read", "arguments": '{"path":"demo.py"}'}},
        ]
        raw_stream = client.request({"messages": _MESSAGES, "stream": True}, run_id="sse", window=500)
        assert raw_stream == stream
        with pytest.raises(ContextOverflow):
            client.chat(_MESSAGES, run_id="overflow", window=95)

    assert len(requests) == 3 and all(request["stream"] is True for request in requests)
    assert all(request["stream_options"]["include_usage"] is True for request in requests)
    assert [entry["status"] for entry in ledger.entries()] == [200, 200, 400]
    assert all(entry["prompt_tokens"] == 80 and entry["completion_tokens"] == 20 for entry in ledger.entries())


def test_custom_rewrite_headers_output_limit_and_openai_cache(tmp_path, monkeypatch):
    monkeypatch.setenv("ASES_TEST_CUSTOM_HEADER", "probe-header-value")
    ledger = Ledger(tmp_path / "ledger")
    profile = _profile(token_param="max_completion_tokens", min_output=120, max_output=150,
                       extra_body={"custom": "default", "top_p": .5, "temperature": 1,
                                   "max_completion_tokens": 135},
                       drop_params=["temperature", "stream_options", "response_format"],
                       extra_headers={"X-Probe": "env:ASES_TEST_CUSTOM_HEADER"},
                       free=True, price_input=77)
    calls = []

    def upstream(method, path, body, headers):
        calls.append((method, path, json.loads(body), headers))
        return _reply(usage={"prompt_tokens": 20, "completion_tokens": 2,
                             "prompt_tokens_details": {"cached_tokens": 15}})

    tools = [{"type": "function", "function": {"name": "hello"}}]
    prompt = estimate_prompt({"messages": _MESSAGES, "tools": tools})
    with _gateway(ledger, profile, upstream, budget=0, job_windows={"C-task-r0": prompt + 12}) as client:
        client.request({"messages": _MESSAGES, "tools": tools, "model": "caller",
                        "custom": "request", "temperature": 0, "max_tokens": 3, "stream": True,
                        "response_format": {"type": "json_object"}, "n": 2},
                       run_id="C-task-r0", window=prompt + 12)
    [(method, path, payload, headers)] = calls
    assert (method, path) == ("POST", "/v1/chat/completions")
    assert payload == {"model": profile.model, "custom": "request", "top_p": .5, "stream": True,
                       "thinking": {"type": "disabled"},
                       "messages": _MESSAGES, "tools": tools, "max_completion_tokens": 12}
    assert headers["X-Probe"] == "probe-header-value" and "Authorization" not in headers
    entry, = ledger.entries()
    assert entry["cache_hit"] == 15 and entry["cache_miss"] == 5 and entry["max_tokens"] == 12
    assert entry["cost_usd"] == 0 and not entry["peak"]
    assert _BASE not in ledger.path.read_text(encoding="utf-8") and "probe-header-value" not in ledger.path.read_text(encoding="utf-8")


def test_profile_reads_key_file_and_custom_pricing_ignores_peak(tmp_path, monkeypatch):
    key_file = tmp_path / "key"
    key_file.write_text("fixture-local-file-key\n", encoding="utf-8", newline="\n")
    profile = replace(_profile(api_key_file=key_file, price_input=1, price_output=2, price_cache_hit=.25),
                      model="deepseek-flash")
    ledger = Ledger(tmp_path / "ledger")
    monkeypatch.setattr(config, "is_peak", lambda: True)

    def upstream(method, path, body, headers):
        assert headers["Authorization"] == "Bearer fixture-local-file-key"
        return _reply(usage={"prompt_tokens": 20, "completion_tokens": 5,
                             "prompt_cache_hit_tokens": 5, "prompt_cache_miss_tokens": 15,
                             "prompt_tokens_details": {"cached_tokens": 100}})

    with _gateway(ledger, profile, upstream) as client:
        client.chat(_MESSAGES, run_id="auth", window=500)
    entry, = ledger.entries()
    assert entry["cost_usd"] == (5 * .25 + 15 + 5 * 2) / 1_000_000 and not entry["peak"]


def test_rate_limit_retries_and_call_fuse_count_a_logical_request_once(tmp_path, monkeypatch):
    waits = []
    monkeypatch.setattr(proxy.time, "sleep", waits.append)
    monkeypatch.setenv("ASES_C_RUN_CALLS", "1")
    monkeypatch.setenv("ASES_C_RUN_USD", "0")
    ledger = Ledger(tmp_path / "ledger")
    responses = iter([(429, [("Retry-After", "3")], b"rate limited"),
                      (503, [("Retry-After", "120")], b"busy"), None, _measured()])

    def upstream(*args):
        response = next(responses)
        if response is None:
            raise ConnectionResetError("test fixture connection")
        return response

    with _gateway(ledger, _profile(max_retries=3), upstream, budget=0) as client:
        assert client.chat(_MESSAGES, run_id="C-task-r0", window=500, max_tokens=64).text == "ok"
        with pytest.raises(BudgetExhausted):
            client.chat(_MESSAGES, run_id="C-task-r0.expert", window=500)
    assert waits == [3, 60, 4]
    call, denied = ledger.entries()
    assert call["retries"] == 3 and call["status"] == 200 and call["cost_usd"] == 0
    assert denied["status"] == 429 and denied["budget_exhausted"] and denied["retries"] == 0


@pytest.mark.parametrize(("selected", "attempts"), [("profiled", 3), ("builtin", 1)])
def test_retry_exhaustion_records_final_status(tmp_path, monkeypatch, selected, attempts):
    ledger = Ledger(tmp_path / "ledger")
    monkeypatch.setattr(proxy.time, "sleep", lambda _: None)
    calls = []

    def upstream(*args):
        calls.append(args)
        return (504, [], b"test gateway timeout") if len(calls) < attempts else (429, [], b"provider budget policy")

    profile = _profile(max_retries=2) if selected == "profiled" else builtin_profile()
    with _gateway(ledger, profile, upstream) as client:
        with pytest.raises(LLMError, match="HTTP 429"):
            client.chat(_MESSAGES, run_id="failure", window=500)
    entry, = ledger.entries()
    assert len(calls) == attempts and entry["status"] == 429
    assert entry.get("retries", 0) == attempts - 1 and not entry.get("budget_exhausted")


def test_retry_after_http_date(monkeypatch):
    monkeypatch.setattr(proxy.time, "time", lambda: 0)
    assert proxy._retry_delay([("retry-after", "Thu, 01 Jan 1970 00:00:10 GMT")], 0) == 10
    assert proxy._retry_delay([("Retry-After", "n/a")], 4) == 16


def test_local_gateway_does_not_use_http_proxy_environment(tmp_path, monkeypatch):
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:1")
    with _gateway(Ledger(tmp_path / "ledger"), _profile(), lambda *_: _measured()) as client:
        assert client.chat(_MESSAGES, run_id="direct", window=500).text == "ok"


def test_cancel_interrupts_backoff(tmp_path):
    ledger = Ledger(tmp_path / "ledger")
    called, cancelled = threading.Event(), threading.Event()
    calls = []

    def upstream(*args):
        calls.append(args)
        called.set()
        return 429, [("Retry-After", "60")], b"busy"

    with _gateway(ledger, _profile(), upstream, cancelled=cancelled) as client, ThreadPoolExecutor(1) as pool:
        future = pool.submit(client.chat, _MESSAGES, run_id="cancel", window=500)
        assert called.wait(2)
        cancelled.set()
        with pytest.raises(LLMError, match="HTTP 409"):
            future.result(2)
    entry, = ledger.entries()
    assert len(calls) == 1 and entry["status"] == 409 and entry["retries"] == 0


def test_backoff_leaves_capacity_for_same_task(tmp_path, monkeypatch):
    ledger = Ledger(tmp_path / "ledger")
    backing_off, retry = threading.Event(), threading.Event()

    def backoff(_):
        backing_off.set()
        assert retry.wait(3)

    calls = []

    def upstream(*args):
        calls.append(args)
        return (429, [], b"busy") if len(calls) == 1 else _measured()

    monkeypatch.setattr(proxy.time, "sleep", backoff)
    with _gateway(ledger, _profile(max_concurrency=1), upstream) as client, ThreadPoolExecutor(2) as pool:
        first = pool.submit(client.chat, _MESSAGES, run_id="C-same-r0", window=500)
        try:
            assert backing_off.wait(2)
            assert client.chat(_MESSAGES, run_id="C-same-r0.expert", window=500, max_tokens=48).text == "ok"
        finally:
            retry.set()
        assert first.result(2).text == "ok"
    assert ledger.summary("C-same-r0", family=True)["n_calls"] == 2
    assert len(calls) == 3


def test_concurrency_applies_across_unrelated_runs(tmp_path):
    ledger = Ledger(tmp_path / "ledger")
    lock, entered, release = threading.Lock(), threading.Event(), threading.Event()
    active = high = 0

    def upstream(*args):
        nonlocal active, high
        with lock:
            active += 1
            high = max(active, high)
            if active == 2:
                entered.set()
        try:
            assert release.wait(3)
            return _measured()
        finally:
            with lock:
                active -= 1

    with _gateway(ledger, _profile(max_concurrency=2), upstream) as client, ThreadPoolExecutor(5) as pool:
        futures = [pool.submit(client.chat, _MESSAGES, run_id=f"run-{i}", window=500) for i in range(5)]
        try:
            assert entered.wait(2)
            assert high == 2
        finally:
            release.set()
        assert [future.result(2).text for future in futures] == ["ok"] * 5
    assert high == 2 and len(ledger.entries()) == 5


def test_json_mode_fallback_is_remembered_even_with_zero_transport_retries(tmp_path):
    ledger = Ledger(tmp_path / "ledger")
    calls = []

    def upstream(method, path, body, headers):
        calls.append(json.loads(body))
        if "response_format" in calls[-1]:
            return 400, [], b'{"error":"unsupported parameter response_format"}'
        return _measured()

    with _gateway(ledger, _profile(max_retries=0), upstream) as client:
        assert client.chat(_MESSAGES, run_id="first", window=500, json_mode=True).text == "ok"
        assert client.chat(_MESSAGES, run_id="second", window=500, json_mode=True).text == "ok"
    assert ["response_format" in call for call in calls] == [True, False, False]
    entries = ledger.entries()
    assert [entry["retries"] for entry in entries] == [1, 0]
    assert all(entry["status"] == 200 and entry["response_format_dropped"] for entry in entries)


def test_missing_usage_is_estimated_for_json_and_stream_and_enforced(tmp_path):
    ledger = Ledger(tmp_path / "ledger")
    sse = (b'data: {"choices":[{"delta":{"reasoning_content":"notes"}}]}\n\n'
           b'data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}],"usage":null}\n\n'
           b'data: [DONE]\n\n')
    responses = iter([_reply("ok", usage={"completion_tokens": "invalid"}),
                      (200, [("Content-Type", "text/event-stream")], sse), _reply("x" * 500)])
    with _gateway(ledger, _profile(), lambda *_: next(responses)) as client:
        assert client.chat(_MESSAGES, run_id="missing", window=100).usage == {"completion_tokens": "invalid"}
        assert client.request({"messages": _MESSAGES, "stream": True}, run_id="stream", window=100) == sse
        with pytest.raises(ContextOverflow):
            client.chat(_MESSAGES, run_id="too-big", window=100)
    first, streaming, overflow = ledger.entries()
    assert all(entry["usage_estimated"] and entry["unmetered"] for entry in (first, streaming, overflow))
    assert first["prompt_tokens"] == estimate_prompt({"messages": _MESSAGES})
    assert first["completion_tokens"] == tokens.estimate("ok")
    assert streaming["completion_tokens"] == tokens.estimate("notesok")
    assert overflow["rejected"] and overflow["status"] == 400
    assert not overflow.get("pre_rejected") and overflow["completion_tokens"] == tokens.estimate("x" * 500)
    assert ledger.summary("missing")["usage_estimated"] == 1


def test_response_redaction_keeps_structured_http_data_valid(tmp_path):
    ledger = Ledger(tmp_path / "ledger")
    profile = _profile(extra_headers={"X-Enable": "true", "X-Probe": "fixture-private-header"})
    content = f"{_BASE.upper()} fixture-private-header"
    body = json.dumps({"choices": [{"delta": {"content": content}}], "ok": True}, ensure_ascii=True).encode()
    sse = b"data: " + body + b"\n\ndata: [DONE]\n\n"
    reply = 200, [("Content-Type", "text/event-stream")], sse
    with _gateway(ledger, profile, lambda *_: reply) as client:
        result = client.request({"messages": _MESSAGES, "stream": True}, run_id="stream-private", window=500)
    event = json.loads(result.splitlines()[0].removeprefix(b"data: "))
    assert event["ok"] is True and event["choices"][0]["delta"]["content"] == f"{_BASE.upper()} [REDACTED]"
    assert result.endswith(b"\n\ndata: [DONE]\n\n")


def test_redactor_hides_private_endpoints_and_keeps_ordinary_text():
    private = SecretRedactor("sk-fixture", base_url="https://gateway.fixture.internal:8443/v1", header_values=["search", "long-header-secret"])
    text = private.text("search https://GATEWAY.fixture.internal:8443/v1 gateway.fixture.internal sk-fixture long-header-secret")
    assert text == "search [REDACTED] [REDACTED] [REDACTED] [REDACTED]"
    for url in ("http://127.0.0.1:8000/v1", "http://localhost:8000/v1", "http://model/v1"):
        source = "bind localhost 127.0.0.1 model = load_model()"
        assert SecretRedactor(None, base_url=url).text(source) == source


@pytest.mark.parametrize(("status", "meaning"), [
    (400, b"context_length_exceeded"), (400, b"maximum context length"), (413, b"CONTEXT WINDOW"),
    (400, b"input too long"), (413, b"Exceeds the supported token maximum"),
])
def test_normalizes_custom_context_errors(tmp_path, status, meaning):
    ledger = Ledger(tmp_path / "ledger")
    with _gateway(ledger, _profile(), lambda *_: (status, [], meaning)) as client:
        with pytest.raises(ContextOverflow, match="maximum context length is 500 tokens"):
            client.chat(_MESSAGES, run_id="overflow", window=500)
    entry, = ledger.entries()
    assert entry["status"] == 400 and entry["rejected"]


def test_builtin_forwards_provider_context_errors_in_original_format(tmp_path):
    ledger = Ledger(tmp_path / "ledger")
    with _gateway(ledger, builtin_profile(), lambda *_: (413, [], b"input too long")) as client:
        with pytest.raises(LLMError, match="HTTP 413"):
            client.chat(_MESSAGES, run_id="passthrough", window=500)
    assert ledger.entries()[0]["status"] == 413


def test_reasoning_content_is_transparent_and_client_handles_think_and_truncation(tmp_path):
    ledger = Ledger(tmp_path / "ledger")
    responses = iter([
        _reply(" \n<think>reasoning</think> answer", reasoning_content="other notes"),
        _reply("<think>unterminated"),
        _reply(None, reasoning_content="working", finish="length"),
    ])
    with _gateway(ledger, _profile(), lambda *_: next(responses)) as client:
        answer = client.chat(_MESSAGES, run_id="thought", window=500)
        assert answer.text == "answer"
        raw = answer.raw["choices"][0]["message"]
        assert "reasoning</think>" in raw["content"] and raw["reasoning_content"] == "other notes"
        assert client.chat(_MESSAGES, run_id="open-think", window=500).text == ""
        with pytest.raises(ReplyTruncated, match="raise max_output or disable thinking"):
            client.chat(_MESSAGES, run_id="truncated", window=500)
    assert ledger.entries("truncated")[0]["reply_truncated"] is True


@pytest.mark.parametrize("verify_tls", [True, False])
def test_profile_tls_options_and_timeout(tmp_path, monkeypatch, verify_tls):
    ca_path = tmp_path / "fixture.pem"
    contexts = []
    loaded = []

    def context():
        result = SimpleNamespace(load_verify_locations=lambda *, cafile: loaded.append(cafile))
        contexts.append(result)
        return result

    calls = []

    class Connection(proxy.http.client.HTTPSConnection):
        def __init__(self, host, port, **options):
            calls.append((host, port, options))

        def request(self, method, path, *, body, headers):
            calls.append((method, path))

        def getresponse(self):
            status, headers, body = _measured()
            return SimpleNamespace(status=status, getheaders=lambda: headers, read=lambda: body)

        def close(self):
            pass

    monkeypatch.setattr(proxy.ssl, "create_default_context", context)
    monkeypatch.setattr(proxy.http.client, "HTTPSConnection", Connection)
    profile = replace(_profile(ca_file=ca_path, timeout_s=57, verify_tls=verify_tls),
                      base_url="https://gateway.fixture.internal:8443/team/v1/")
    with _gateway(Ledger(tmp_path / "ledger"), profile) as client:
        assert client.chat(_MESSAGES, run_id="tls", window=500).text == "ok"
    [(host, port, options), request] = calls
    assert (host, port, options["timeout"], request) == ("gateway.fixture.internal", 8443, 57,
                                                        ("POST", "/team/v1/chat/completions"))
    if verify_tls:
        assert options["context"] is contexts[0]
        assert loaded == [str(ca_path)]
    else:
        assert not loaded
        assert options["context"].verify_mode == ssl.CERT_NONE and not options["context"].check_hostname


def test_custom_profile_no_think_policy(tmp_path):
    calls = []

    def upstream(method, path, body, headers):
        calls.append(json.loads(body))
        return _measured()

    # Default (`no_think=True`, i.e. `ases serve` without `--think`) disables thinking for custom too.
    with _gateway(Ledger(tmp_path / "a"), _profile(), upstream) as client:
        client.chat(_MESSAGES, run_id="raw-a", window=500)
    assert calls[-1]["thinking"] == {"type": "disabled"}

    # `--think` (no_think=False) leaves thinking untouched for custom profiles.
    calls.clear()
    with _gateway(Ledger(tmp_path / "b"), _profile(), upstream, no_think=False) as client:
        client.chat(_MESSAGES, run_id="raw-b", window=500)
    assert "thinking" not in calls[-1]
