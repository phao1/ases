"""Transport-level tests using in-memory HTTP responses, no sockets or model service."""

import io
import json

import pytest

from ases import config
from ases.context import Archive
from ases.core import orchestrator as orch
from ases.core.experts import ask_region
from ases.core.trace import TraceRecorder
from ases.gateway import proxy
from ases.gateway.client import FakeClient, ReasoningOverflow
from ases.gateway.output import (
    CALL, CHUNK, PRODUCER_HEADER, REQUEST_HEADER, OutputMeter, prefix_manifest, reasoning_limit,
)
from ases.index.partition import Region
from ases.ledger import Ledger
from ases.models import ModelProfile
from ases.privacy import SecretRedactor


def _delta(**values):
    return b"data: " + json.dumps({"choices": [{"delta": values}]}).encode() + b"\r\n"


def _handler(monkeypatch, ledger, **kwargs):
    monkeypatch.setattr(proxy, "ThreadingHTTPServer", lambda addr, handler: handler)
    handler = proxy.make_server(0, None, ledger, 100, **kwargs)
    return object.__new__(handler)


def _run(h, run="C-test-r0.expert", body=None, window=20000):
    body = json.dumps({"model": config.MODEL, "messages": [{"role": "user", "content": "fee.py:2"}],
                       "max_tokens": 100, **(body or {})}).encode()
    h.command = "POST"
    h.rfile = io.BytesIO(body)
    request_id, producer = CALL.get() or ("a" * 32, "expert:r2")
    h.headers = {"Content-Length": str(len(body)), REQUEST_HEADER: request_id, PRODUCER_HEADER: producer}
    response = []
    h._respond = lambda *args: response.append(args)
    h._forward(run, window, "/v1/chat/completions")
    return response[0]


class _Stream:
    status = 200

    def __init__(self, lines):
        self.lines = iter(lines)
        self.reads = 0
        self.closed = False

    def getheaders(self):
        return [("Content-Type", "text/event-stream; charset=utf-8")]

    def readline(self):
        self.reads += 1
        line = next(self.lines, b"")
        if isinstance(line, Exception):
            raise line
        return line

    def close(self):
        self.closed = True


def _transport(monkeypatch, stream):
    requests = []

    class Connection:
        def __init__(self, host, timeout):
            self.timeout = timeout

        def request(self, method, path, body, headers):
            requests.append((self.timeout, json.loads(body), headers))

        def getresponse(self):
            return stream

        def close(self):
            stream.close()

    monkeypatch.setattr(proxy.http.client, "HTTPSConnection", Connection)
    return requests


def test_streaming_cutoff_closes_before_next_line_and_links_real_expert_trace(tmp_path, monkeypatch):
    monkeypatch.setenv("ASES_REASONING_LIMIT", "5")
    stream = _Stream([_delta(reasoning_content="partial"),
                      _delta(reasoning_content=" thought goes here"), _delta(content="must never read")])
    requests = _transport(monkeypatch, stream)
    ledger = Ledger(tmp_path / "ledger.jsonl")
    h = _handler(monkeypatch, ledger, no_think=False)
    trace = TraceRecorder(tmp_path / "traces" / "test.json", "C-test-r0", ledger=ledger)

    def respond(_):
        status, _, payload = _run(h)
        assert status == 422 and json.loads(payload)["error"]["code"] == "reasoning_overflow"
        assert b"thought" not in payload
        raise ReasoningOverflow("reasoning_overflow")

    (tmp_path / "m.py").write_text("def f():\n    return 1\n")
    idx = orch.build_index(tmp_path, llm=None, run_id="C-test-r0", window=6000)
    idx.regions = [Region("r2", ["m.py"], 30000)]
    result = ask_region(idx, tmp_path, "r2", "q", llm=FakeClient(responder=respond),
                        run_id="C-test-r0", window=6000, trace=trace)
    trace.finalize()
    assert "reasoning_overflow" in result
    assert stream.reads == 2 and stream.closed and len(requests) == 1
    timeout, fields, headers = requests[0]
    assert timeout == 180 and fields["stream"] and fields["stream_options"]["include_usage"]
    assert REQUEST_HEADER not in headers and PRODUCER_HEADER not in headers
    entry, = ledger.entries()
    assert entry["rejected"] and entry["unmetered"] and entry["usage_estimated"]
    manifest = entry["context"]
    assert manifest["partial"] and manifest["incremental"] and manifest["producer"] == "expert:r2"
    assert manifest["refs"] == ["fee.py:L2-2"]
    segment, = manifest["chunks"]
    assert segment["address"].startswith("ctx:think#C-test-r0.expert.")
    row = Archive.read(tmp_path, manifest["archive_id"], segment["address"])
    assert row["partial"] and row["content"] == "partial thought goes here"
    assert "thought goes here" not in trace.jsonl_path.read_text() + trace.spans_path.read_text()
    section = json.loads(trace.spans_path.read_text())["steps"][0]
    span, = section["expert_llm"]
    assert span["status"] == 422 and span["error"] == "reasoning_overflow"
    cutoff, = [event for event in section["context"] if event["name"] == "reasoning_overflow"]
    assert cutoff["addresses"] == [segment["address"]] and cutoff["request_id"] == entry["request_id"]


def test_stream_success_reassembled_and_cache_attribution_conserves_totals(tmp_path, monkeypatch):
    stream = _Stream([_delta(reasoning_content="hidden"), _delta(content="ok"),
                      b'data: {"choices":[],"usage":{"prompt_tokens":42,"completion_tokens":11,'
                      b'"prompt_tokens_details":{"cached_tokens":21}}}\n', b"data: [DONE]\n"])
    _transport(monkeypatch, stream)
    ledger = Ledger(tmp_path / "ledger.jsonl")
    status, headers, body = _run(_handler(monkeypatch, ledger))
    assert status == 200 and ("Content-Type", "application/json") in headers
    assert json.loads(body)["choices"][0]["message"]["content"] == "ok"
    entry, = ledger.entries()
    trace = TraceRecorder(tmp_path / "traces" / "trace.json", "x", ledger=ledger)
    trace.record("expert_llm_call", "llm", args={"request_id": entry["request_id"],
                 "run_id": entry["run_id"], "input": [{"role": "system", "content": "rules"},
                                                       {"role": "user", "content": "task"}]})
    trace.finalize()
    span, = json.loads(trace.spans_path.read_text())["steps"][0]["expert_llm"]
    assert [c["kind"] for c in span["context"]["chunks"]] == ["think", "out"]
    rows = span["attribution"]
    assert sum(x["tokens"] for x in rows["input"]) == 42
    assert sum(x["cache_hit"] for x in rows["input"]) == 21
    assert sum(x["tokens"] for x in rows["output"]) == 11
    assert sum(x["cost_usd"] for x in rows["input"] + rows["output"]) == pytest.approx(entry["cost_usd"])


def test_buffered_reported_reasoning_preserves_measured_cost_no_retry(tmp_path, monkeypatch):
    monkeypatch.setenv("ASES_REASONING_LIMIT", "10")
    data = {"choices": [{"message": {"content": "ignored"}}],
            "usage": {"prompt_tokens": 30, "completion_tokens": 24,
                      "completion_tokens_details": {"reasoning_tokens": 20}}}
    ledger = Ledger(tmp_path / "ledger")
    h = _handler(monkeypatch, ledger, upstream=lambda *a: (200, [], json.dumps(data).encode()))
    status, _, body = _run(h)
    assert status == 422 and b"ignored" not in body
    entry, = ledger.entries()
    assert "usage_estimated" not in entry and entry["completion_tokens"] == 24
    assert entry["context"]["reported_reasoning_tokens"] == 20
    assert ledger.total_cost() == config.cost_usd(config.MODEL, 0, 30, 24, peak=entry["peak"])


def test_interrupted_stream_does_not_retry_or_return_partial(tmp_path, monkeypatch):
    stream = _Stream([_delta(content="cut here"), ConnectionResetError()])
    requests = _transport(monkeypatch, stream)
    ledger = Ledger(tmp_path / "ledger")
    status, _, payload = _run(_handler(monkeypatch, ledger))
    assert status == 502 and b"cut here" not in payload and len(requests) == 1
    entry, = ledger.entries()
    assert entry["usage_estimated"] and entry["context"]["partial"] and entry["context"]["interrupted"]


def test_expert_retries_capped_and_limit_disabled(tmp_path, monkeypatch):
    monkeypatch.setenv("ASES_REASONING_LIMIT", "0")
    assert reasoning_limit(expert=True) == 0
    profile = ModelProfile("fake", "https://example.org/v1", "test", 32768, max_retries=5)
    calls = []
    monkeypatch.setattr(proxy.time, "sleep", lambda _: None)

    def upstream(*args):
        calls.append(args)
        return 503, [], b"busy"

    ledger = Ledger(tmp_path / "ledger")
    h = _handler(monkeypatch, ledger, upstream=upstream, profile=profile)
    assert _run(h)[0] == 503
    assert len(calls) == 2 and ledger.entries()[0]["retries"] == 1


def test_redact_across_delta_and_chunk_boundaries_inline_split_tags(tmp_path):
    meter = OutputMeter(0)
    secret = "private-example-marker"
    for part in ["<thi", "nk>", "a" * 2450 + secret[:10], secret[10:] + "你" * 1800,
                 "</th", "ink>visible", " answer"]:
        meter.feed(json.loads(_delta(content=part)[6:]))
    meter.finish(b"")
    manifest = meter.manifest(tmp_path, SecretRedactor(None, secrets=[secret]), {}, "run", "expert", partial=False)
    assert len(manifest["chunks"]) >= 4
    assert max(c["tokens"] for c in manifest["chunks"]) <= CHUNK
    rows = [Archive.read(tmp_path, manifest["archive_id"], c["address"]) for c in manifest["chunks"]]
    text = "".join(row["content"] for row in rows)
    assert secret not in text and "[REDACTED]" in text and rows[-1]["content"] == "visible answer"
    assert rows[-1]["kind"] == "out" and all(row["kind"] == "think" for row in rows[:-1])


def test_prefix_identity_and_parallel_equal_length_request_join(tmp_path):
    def fingerprint(system, task):
        return prefix_manifest({"messages": [{"role": "system", "content": system},
                                              {"role": "user", "content": task}]})["address"]
    assert fingerprint("A", "task1") == fingerprint("A", "task2") != fingerprint("B", "task2")
    ledger = Ledger(tmp_path / "ledger")
    for n in (1, 2):
        ledger.record({"run_id": "r.expert", "request_id": str(n), "prompt_tokens": 42, "cost_usd": n})
    trace = TraceRecorder(tmp_path / "traces" / "trace.json", "r", ledger=ledger)
    for n in (2, 1):
        trace.record("expert_llm_call", "llm", args={"run_id": "r.expert", "request_id": str(n),
                                                     "prompt_tokens": 42})
    trace.finalize()
    rows = json.loads(trace.spans_path.read_text())["steps"][0]["expert_llm"]
    assert [r["cost_usd"] for r in rows] == [2, 1]


def test_incomplete_sse_eof_is_not_a_success(tmp_path, monkeypatch):
    stream = _Stream([_delta(content="not a completion")])
    _transport(monkeypatch, stream)
    ledger = Ledger(tmp_path / "ledger")
    status, _, body = _run(_handler(monkeypatch, ledger))
    assert status == 502 and b"not a completion" not in body
    assert ledger.entries()[0]["context"]["interrupted"]


def test_below_limit_stream_still_subject_to_window(tmp_path, monkeypatch):
    stream = _Stream([_delta(content="do not return"),
                      b'data: {"choices":[],"usage":{"prompt_tokens":90,"completion_tokens":15}}\n',
                      b"data: [DONE]\n"])
    _transport(monkeypatch, stream)
    ledger = Ledger(tmp_path / "ledger")
    status, _, body = _run(_handler(monkeypatch, ledger), window=100)
    assert status == 400 and b"do not return" not in body
    assert ledger.entries()[0]["context"]["partial"]


def test_client_private_headers_and_typed_failure(monkeypatch):
    import urllib.error
    from ases.gateway.client import ProxyClient
    from ases.gateway.output import call_scope

    client = ProxyClient()

    def failure(request, **kwargs):
        headers = {name.lower(): value for name, value in request.header_items()}
        assert headers[REQUEST_HEADER.lower()] == request_id
        assert headers[PRODUCER_HEADER.lower()] == "expert:r1"
        raise urllib.error.HTTPError(request.full_url, 422, "error", {},
                                     io.BytesIO(b'{"error":{"code":"reasoning_overflow"}}'))

    monkeypatch.setattr(client._opener, "open", failure)
    with call_scope("expert:r1") as request_id, pytest.raises(ReasoningOverflow):
        client.chat([], run_id="r.expert", window=10000)
    assert CALL.get() is None
