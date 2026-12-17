"""Exercise platform evidence without any service or task submissions."""

import json
from unittest.mock import Mock, call

import pytest

from ases.eval_observability import TraceReadError, trace
from ases.eval_platform import EvalContent, EvalPlatformError


def _client(data: bytes = b"", *, clipped=False):
    client = Mock()
    client.artifacts.return_value = [{"id": 1, "kind": "agent_log", "historical": True},
                                     {"artifact_id": "2", "kind": "agent_log", "historical": "false"},
                                     {"id": 3, "kind": "patch", "bytes": 15}]

    def artifact(eid, aid, ident, *, download=False):
        if ident == 3:
            assert not download
            return EvalContent(b"diff --git a b\n", 15, False)
        assert ident == "2"
        return EvalContent(data, len(data), clipped)

    client.artifact.side_effect = artifact
    return client


@pytest.mark.parametrize("envelope", ["log", "stdout", None])
@pytest.mark.parametrize("event", ["result", "step_finish"])
def test_parse_current_log_only_and_keep_telemetry(envelope, event):
    telemetry = {"opencode": "scout", "opencode_steps": 2, "opencode_status": "succeeded",
                 "requested_window": 200000, "max_delivered_tokens": 8000,
                 "calls": {"main": 2, "opencode": 3}, "simulated": True}
    row = ({"type": event, "is_error": False, "ases": telemetry} if event == "result" else
           {"type": event, "part": {"reason": "stop", "ases": telemetry}})
    log = "\ufeff" + json.dumps(row)
    data = json.dumps({envelope: log, "attempt_id": 9, "evaluation_id": 7}) if envelope else log
    client = _client(data.encode())
    result = trace(client, 7, "9", full=True, verify_patch=True)
    assert client.artifact.call_args_list == [call(7, "9", "2", download=True), call(7, "9", 3)]
    assert result["summary"]["ases"] == telemetry
    assert result["summary"]["patch"] == "nonempty"
    assert result["readback"]["historical_logs"] == 1 and result["readback"]["current_logs"] == 1
    assert result["readback"].get("envelope") == envelope


@pytest.mark.parametrize("data,code", [
    (b"", "empty_log"), (b"  (no log)\n", "empty_log"), (b"private unsupported text", "unrecognized"),
    (b'{"stdout":"(no log)"}', "empty_log"),
    (b'{"log":"private","attempt_id":"10"}', "wrong_attempt"),
    (b'{"log":"private","evaluation_id":8}', "wrong_attempt"),
    (b'{"stdout":"private","historical":true}', "wrong_attempt"),
    (b'{"type":"system","log":"private"}', "unrecognized"),
])
def test_incomplete_logs_are_diagnosed_without_keeping_the_body(data, code):
    with pytest.raises(TraceReadError) as error:
        trace(_client(data), 7, "9", full=True, verify_patch=True)
    details = error.value.details
    assert details["code"] == code and details["patch"] == "nonempty" and details["read_bytes"] == len(data)
    assert "private" not in str(error.value) + str(details)


@pytest.mark.parametrize("rows,code", [
    ([], "missing_log"), ([{"kind": "agent_log"}], "invalid_id"),
    ([{"kind": "agent_log", "id": 3, "historical": True}], "historical_only"),
    ([{"kind": "agent_log", "id": n} for n in (1, 2)], "ambiguous_log"),
])
def test_disambiguate_artifact_list_failures(rows, code):
    client = _client()
    client.artifacts.return_value = rows
    with pytest.raises(TraceReadError) as error:
        trace(client, 7, "9", full=True)
    assert error.value.details["code"] == code
    client.artifact.assert_not_called()


def test_do_not_treat_a_clipped_download_as_a_complete_log():
    client = _client(b'{"type":"result","is_error":false,"ases":{"opencode":"scout"}}', clipped=True)
    assert trace(client, 7, "9")["readback"]["clipped"]
    with pytest.raises(TraceReadError) as error:
        trace(client, 7, "9", full=True)
    assert error.value.details["code"] == "clipped"
    client.artifacts.side_effect = EvalPlatformError("private", status=502, http_status=503)
    with pytest.raises(TraceReadError) as error:
        trace(client, 7, "9", full=True)
    assert error.value.details == {"code": "list_error", "http_status": 503}


@pytest.mark.parametrize("prefix", ["[stdout] ", "data: ", "2026-01-01T00:00:00.000Z stdout F "])
def test_transport_prefixes_only_at_record_start(prefix):
    event = json.dumps({"type": "result", "is_error": False, "ases": {"opencode": "scout"}})
    result = trace(_client((prefix + event).encode()), 7, "9", full=True)
    assert result["readback"]["format"]["prefixed"] and result["summary"]["ases"] == {"opencode": "scout"}
    with pytest.raises(TraceReadError, match="未识别"):
        trace(_client(("private answer " + prefix + event).encode()), 7, "9")


def test_transport_lines_ignore_stderr_and_reject_mixed_attempts():
    event = {"type": "result", "is_error": False, "ases": {"opencode": "scout"}}
    rows = [{"stream": "stdout", "log": json.dumps(event), "attempt_id": 9},
            {"stream": "stderr", "log": json.dumps({"type": "result", "is_error": True})}]
    def data():
        return "\n".join(map(json.dumps, rows)).encode()

    result = trace(_client(data()), 7, "9", full=True)
    assert result["summary"]["failed"] is False and result["readback"]["format"]["finish_events"] == 1
    rows.append({"events": [dict(event, attempt_id=10)]})
    with pytest.raises(TraceReadError) as error:
        trace(_client(data()), 7, "9", full=True)
    assert error.value.details["code"] == "wrong_attempt"


def test_plain_console_and_embedded_examples_cannot_attest_to_execution():
    fake = {"type": "result", "is_error": False, "ases": {"opencode": "scout"}}
    output = "\x1b[0m\n> build · private-model\n\n← \x1b[0mEdit private-file.py\n" + json.dumps(fake)
    for payload, code in [(output, "opencode_text"), (json.dumps({"role": "assistant", "events": [fake]}), "unrecognized"),
                          (json.dumps({"type": "system", "stdout": json.dumps(fake)}), "unrecognized")]:
        with pytest.raises(TraceReadError) as error:
            trace(_client(payload.encode()), 7, "9", full=True, verify_patch=True)
        details = error.value.details
        assert details["code"] == code and details["patch"] == "nonempty"
        assert "private" not in json.dumps(details) and details["format"]["finish_events"] == 0
        if code == "opencode_text":
            assert details["format"]["ansi"] and details["format"]["tool_lines"] == 1
