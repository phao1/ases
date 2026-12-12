"""Exercise platform evidence without any service or task submissions."""

import json
from unittest.mock import Mock

import pytest

from ases.eval_observability import TraceReadError, trace
from ases.eval_platform import EvalContent, EvalPlatformError


def _client(data: bytes = b"", *, clipped=False):
    client = Mock()
    client.artifacts.return_value = [{"id": 1, "kind": "agent_log", "historical": True},
                                     {"artifact_id": "2", "kind": "agent_log", "historical": "false"},
                                     {"id": 3, "kind": "patch", "bytes": 17}]
    client.artifact.return_value = EvalContent(data, len(data), clipped)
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
    client.artifact.assert_called_once_with(7, "9", "2", download=True)
    assert result["summary"]["ases"] == telemetry
    assert result["summary"]["patch"] == "nonempty"
    assert result["readback"]["historical_logs"] == 1 and result["readback"]["current_logs"] == 1
    assert result["readback"].get("envelope") == envelope


@pytest.mark.parametrize("data,code", [
    (b"", "empty_log"), (b"  (no log)\n", "empty_log"), (b"private unsupported text", "unrecognized"),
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
