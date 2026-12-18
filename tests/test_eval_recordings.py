"""Attempt-level diagnostics may return only anonymous facts from platform recordings."""

import json
from unittest.mock import Mock, call

import pytest

from ases.eval_platform import EvalContent, EvalPlatformError
from ases.eval_recordings import rounds_fact, runner_fact


def _content(value, *, clipped=False):
    return EvalContent(json.dumps(value).encode(), None, clipped)


_REQUEST = {"model": "private", "messages": [{"role": "user", "content": "private"}]}


@pytest.mark.parametrize("data", [
    {"rounds": [{"request": _REQUEST}]},
    {"data": {"turns": [{"request_body": json.dumps(_REQUEST)}]}},
    {"results": [{"req": {"body": _REQUEST}}]},
    {"items": [_REQUEST]},
    json.dumps({"requests": [_REQUEST]}),
])
def test_wrapped_request_data_does_not_download_other_files(data):
    platform = Mock()
    platform.rounds.return_value = _content(data)
    fact = rounds_fact(platform, 11, "22")
    assert "1 条请求记录" in fact and "private" not in fact
    platform.model_io.assert_not_called()


@pytest.mark.parametrize("unusable", [None, [], {}, {"data": []}, {"error": "private", "items": [_REQUEST]},
    {"other": [{"request": _REQUEST}]}, {"attempt_id": "23", "rounds": [_REQUEST]},
    {"turns": [{"evaluation_id": 12, "request": _REQUEST}]}, [{"historical": True, "request": _REQUEST}],
    [{"other": "private"}, {"request": _REQUEST}], {"items": [_REQUEST], "results": [_REQUEST]},
    [{"response": {"tool": {"request": _REQUEST}}}],
])
def test_ambiguous_or_missing_requests_fall_back_to_incremental_once(unusable):
    platform = Mock()
    platform.rounds.return_value = _content(unusable)
    platform.model_io.return_value = ["private", {"filename": "turns.json"}, "turns-incremental.json"]
    scout = [{"type": "function", "function": {"name": n}} for n in ("read", "glob", "grep")]
    main = [{"name": n} for n in ("ask_region", "Read", "Edit", "board", "done")]
    rows = [{"request": {**_REQUEST, "tools": tools}} for tools in (scout, main)]
    platform.model_io_file.return_value = _content({"turns": rows})
    fact = rounds_fact(platform, 11, "22")
    assert "turns-incremental.json 列出 2 条请求记录" in fact and "private" not in fact
    assert "OpenCode 只读探查" in fact and "ASES 主控" in fact
    assert fact.count("条请求记录") == 1
    platform.model_io_file.assert_called_once_with(11, "22", "turns-incremental.json")


def test_clipped_and_failed_previews_do_not_prevent_full_format_fallback():
    platform = Mock()
    platform.rounds.return_value = _content([_REQUEST], clipped=True)
    platform.model_io.return_value = ["turns.json", "turns-incremental.json", "private/turns.json"]
    platform.model_io_file.side_effect = [EvalPlatformError("private"), _content({"turns": [_REQUEST]})]
    fact = rounds_fact(platform, 11, "22")
    assert "超出预览上限" in fact and "turns.json 列出 1 条请求记录" in fact and "private" not in fact
    assert platform.model_io_file.call_args_list == [call(11, "22", name) for name in ("turns-incremental.json", "turns.json")]


def test_runner_only_reports_exact_signals_and_command_limits():
    platform = Mock()
    command = b"sh -c timeout -s TERM -k 30 4800 /usr/local/bin/opencode run private"
    platform.run_log.return_value = EvalContent(command + b"\nases-agent: Attempt stopped by SIGTERM", None, False)
    fact = runner_fact(platform, 11)
    assert "4800 秒限时" in fact and "SIGTERM" in fact and "private" not in fact
    platform.run_log.return_value = EvalContent(b"example " + command + b"\nquoted SIGTERM", None, False)
    assert "4800" not in runner_fact(platform, 11) and "SIGTERM" not in runner_fact(platform, 11)
    platform.run_log.return_value = EvalContent(command, None, True)
    assert "4800" not in runner_fact(platform, 11)
