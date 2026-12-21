import json
from http.client import HTTPResponse
from io import BufferedReader, BytesIO
from unittest.mock import Mock

import pytest

from ases import eval_diagnosis, eval_trace
from ases.eval_metrics import experiment_metrics
from ases.eval_platform import EvalContent, EvalPlatformError


def _experiment(tasks=("a", "b", "c")):
    configs = [
        {"key": "reference", "abilities": [], "opencode": "native", "window": 1_000_000},
        {"key": "full", "abilities": ["map", "board", "experts", "verify"], "opencode": "scout", "window": 200_000},
        {"key": "no_verify", "abilities": ["map", "board", "experts"], "opencode": "scout", "window": 200_000},
    ]
    plan = {"tasks": list(tasks), "arms": configs, "repeats": [1], "comparisons": [
        {"key": "north", "left": 1, "right": 0}, {"key": "verify", "left": 1, "right": 2}]}
    arms = []
    for index, config in enumerate(configs):
        attempts = [{"id": 100 * (index + 1) + i, "task": {"short_id": task}, "resolved": False,
                     "status": "done", "prompt": "private task content"} for i, task in enumerate(tasks)]
        arms.append({"id": config["key"], "status": "done", "abilities": config["abilities"], "rounds": [
            {"rep": 1, "attempts": attempts, "evaluation_id": 90 + index}]})
    return plan, arms


def _run(plan, arms, traces=None, **kwargs):
    traces = traces or {}
    metrics = experiment_metrics(plan, arms, traces)
    return eval_diagnosis.diagnose(plan, arms, traces, metrics=metrics, **kwargs)


def test_evidence_prioritises_matched_regression_and_retains_failed_test_indices():
    plan, arms = _experiment()
    arms[0]["rounds"][0]["attempts"][2]["resolved"] = True
    arms[2]["rounds"][0]["attempts"][2]["resolved"] = True
    arms[1]["rounds"][0]["attempts"][0].update(status="error", agent_exit=143)
    arms[1]["rounds"][0]["attempts"][1].update(status="failed", resolved=None)
    traces = {"full": {(1, "202"): {"turns": 4, "abilities": {"experts": 2, "board": 3},
                                     "ases": {"expert_claims": 3, "retained_claims": 1}}}}
    client = Mock()
    client.tests.return_value = [{"outcome": "pass"}, {"name": "private testcase", "passed": False}]
    client.artifacts.return_value = [{"kind": "patch", "id": 1, "bytes": 0}]
    report = _run(plan, arms, traces, client=client)
    assert report["source"] == "rules" and report["total_failures"] == 5
    first, *rest = report["evidence"]
    assert (first["arm"], first["task"], first["evaluation_id"], first["attempt_id"]) == (1, "c", 91, "202")
    facts = "".join(first["facts"])
    assert "1M 的原生 OpenCode 对照组通过" in facts and "关闭黑板证据核验" in facts
    assert "区域提问 2 次" in facts and "第 2 条" in facts and "1/3" in facts
    assert report["findings"][0]["evidence_ids"] == ["E1"]
    assert "专家" in report["findings"][0]["hypothesis"]
    other = {row["task"]: row for row in rest if row["arm"] == 1}
    assert other["a"]["passed"] is None and "143" in "".join(other["a"]["facts"])
    assert other["b"]["passed"] is False and "0 字节" in "".join(other["b"]["facts"])
    assert "private" not in json.dumps(report)
    client.tests.assert_called_once_with(91, "202")
    client.artifacts.assert_called_once_with(91, "201")


def test_case_limit_scope_and_missing_telemetry():
    plan, arms = _experiment(list("abcdefghijklmnop"))
    attempts = arms[1]["rounds"][0]["attempts"]
    attempts[0]["historical"] = True
    attempts.append(attempts[1].copy())
    attempts.append({"short_id": "outside", "status": "failed"})
    attempts[2].update(status="aborted")
    client = Mock()
    client.tests.side_effect = EvalPlatformError("private issue")
    report = _run(plan, arms, client=client)
    assert report["total_failures"] == 29 and len(report["evidence"]) == 8 and "21" in report["summary"]
    assert client.tests.call_count == 3
    assert all(row["task"] not in "abc" and "轨迹摘要暂缺。" in row["facts"] for row in report["evidence"])
    assert "private" not in json.dumps(report)
    assert report["findings"][0]["title"] == "缺少轨迹"


def test_trace_markers_only_keep_public_tool_names_and_event_numbers():
    events = [{"type": "tool_use", "part": {"tool": tool, "callID": str(index),
               "state": {"status": "error", "input": {"command": "private"}, "error": "private"}}}
              for index, tool in enumerate(("Edit", "private", "opencode_read", "Bash"))]
    trace = eval_trace.parse(json.dumps(events))
    markers = eval_diagnosis.trace_markers(trace)
    assert markers["tool_errors"] == [{"n": 1, "tool": "Edit"}, {"n": 2, "tool": "其他工具"},
                                      {"n": 3, "tool": "opencode_read"}]
    plan, arms = _experiment(("a",))
    report = _run(plan, arms, {"full": {(1, "200"): {**trace["summary"], **markers}}})
    assert "#1 Edit" in "".join(report["evidence"][0]["facts"])
    assert "private" not in json.dumps(report)


def test_scout_failure_and_window_rejections_have_distinct_validation_plans():
    plan, arms = _experiment(("a", "b"))
    traces = {"full": {
        (1, "200"): {"failed": True, "ases": {"opencode": "scout", "opencode_status": "failed"}},
        (1, "201"): {"failed": False, "ases": {"rejected": 2, "unmetered": 0, "window": 200000,
                                                "max_delivered_tokens": 192030}},
    }}
    report = _run(plan, arms, traces)
    first, second = report["findings"][:2]
    assert first["title"] == "OpenCode 探查失败" and first["evidence_ids"] == ["E1"]
    assert second["title"] == "上下文超窗" and second["evidence_ids"] == ["E2"]
    facts = "".join(report["evidence"][1]["facts"])
    assert "拒绝了 2 次" in facts and "192030" in facts


def test_counter_signals_need_actual_evidence_and_enabled_review():
    plan, arms = _experiment(("a", "b"))
    traces = {"full": {
        (1, "200"): {"abilities": {"experts": 5, "board": 4, "verify": 1}},
        (1, "201"): {"ases": {"board_claims": 4, "reviewed_claims": 2, "abilities": ["board", "verify"]}}},
        "no_verify": {(1, "300"): {"ases": {"board_claims": 3, "reviewed_claims": 0, "abilities": ["board"]}}}}
    report = _run(plan, arms, traces)
    reviewed = [row for row in report["findings"] if row["title"] == "黑板条目尚未复核"]
    assert len(reviewed) == 1 and reviewed[0]["evidence_ids"] == ["E2"]
    assert not any("专家" in row["title"] for row in report["findings"])


@pytest.mark.parametrize("formal", [True, False])
def test_no_analysis_for_held_out_or_only_native_failures(monkeypatch, formal):
    plan, arms = _experiment()
    plan["formal"] = formal
    if not formal:
        for arm in arms[1:]:
            for attempt in arm["rounds"][0]["attempts"]:
                attempt["resolved"] = True
    client = Mock()
    http = Mock(side_effect=AssertionError)
    monkeypatch.setattr(eval_diagnosis, "HTTPConnection", http)
    result = _run(plan, arms, client=client, inferhub=True)
    assert not client.mock_calls and not result["evidence"] and not result["findings"]
    assert "attempted_model" not in result and "model_error" not in result
    http.assert_not_called()


def test_quick_success_also_exercises_inferhub_without_inventing_failures(monkeypatch):
    plan, arms = _experiment(["private-case"])
    plan.update(key="quick", arms=[plan["arms"][1]], opencode_version="demo", comparisons=[])
    plan["arms"][0]["time_limit_s"] = 300
    arm = arms[1]
    arm["rounds"][0]["attempts"][0]["resolved"] = True
    finding = {"title": "联调", "hypothesis": "已取得判题记录", "suggestion": "随后做配对检查", "evidence_ids": ["E1"]}
    infer = Mock(return_value={"choices": [{"message": {"content": json.dumps({"findings": [finding]})}}]})
    monkeypatch.setattr(eval_diagnosis, "_inferhub", infer)
    report = _run(plan, [arm], inferhub=True, model="analyst")
    assert report["source"] == "inferhub" and report["total_failures"] == 0
    assert report["evidence"][0]["passed"] and report["findings"] == [finding]
    facts = "".join(report["evidence"][0]["facts"])
    assert "平台判题通过" in facts and "不能归因于 ASES" in facts and "该次 ASES 已通过" not in facts
    assert "private-case" not in str(infer.call_args) and "平台标记执行错误" not in str(infer.call_args)


def test_model_catalog_and_automatic_review_use_the_same_chat_models(monkeypatch):
    listing = {"data": [{"id": name} for name in ("embedding", "company/a", "company/a", "rerank",
                                                  "bad id", "https://example.org", None, "team/b:1")]}
    proxy = Mock(side_effect=[listing, listing, TimeoutError("internal details")])
    monkeypatch.setattr(eval_diagnosis, "_inferhub", proxy)
    assert eval_diagnosis.analysis_models() == ["company/a", "team/b:1"]
    plan, arms = _experiment(["only"])
    report = _run(plan, arms, inferhub=True)
    assert proxy.call_args.args[1]["model"] == report["attempted_model"] == "company/a"
    assert report["source"] == "rules" and "超时" in report["model_error"]
    assert "internal details" not in str(report)


@pytest.mark.parametrize(("reply", "cause"), [
    (TimeoutError(), "超时"), (ConnectionRefusedError(), "无法连接"),
    ({"data": {}}, "格式"), ({"data": [{"id": "embedding"}]}, "没有可用"),
])
def test_model_catalog_names_the_failure_and_does_not_request_analysis(monkeypatch, reply, cause):
    proxy = Mock(side_effect=[reply])
    monkeypatch.setattr(eval_diagnosis, "_inferhub", proxy)
    plan, arms = _experiment(["only"])
    report = _run(plan, arms, inferhub=True)
    proxy.assert_called_once_with("/v1/models")
    assert report["source"] == "rules" and cause in report["model_error"]
    assert "attempted_model" not in report and report["findings"]


@pytest.mark.parametrize(("body", "cause"), [
    ({"error": {"message": "private details"}}, "HTTP 200"),
    ({"choices": [{"finish_reason": "length", "message": {"content": None}}]}, "截断"),
])
def test_failed_model_reply_does_not_get_mistaken_for_a_success(monkeypatch, body, cause):
    http = Mock()
    response = http.return_value.getresponse.return_value
    response.status = 200
    response.read.return_value = json.dumps(body).encode()
    monkeypatch.setattr(eval_diagnosis, "HTTPConnection", http)
    plan, arms = _experiment(["only"])
    report = _run(plan, arms, inferhub=True, model="office/chat")
    assert report["source"] == "rules" and cause in report["model_error"]
    assert report["attempted_model"] == "office/chat" and "private details" not in str(report)
    assert http.call_count == (2 if cause == "截断" else 1)


def _stream_reply(*events, content_type="text/event-stream; charset=utf-8"):
    # Real chunked HTTP parsing, including a split inside a multibyte UTF-8 character.
    frames = [e if isinstance(e, str) else json.dumps(e, ensure_ascii=False) for e in events]
    data = (": keep-alive\r\n\r\n" + "".join(f"data: {frame}\r\n\r\n" for frame in frames)).encode()
    cut = next((i + 1 for i, byte in enumerate(data) if byte >= 128), 12)
    body = b"".join(b"%x\r\n" % len(chunk) + chunk + b"\r\n" for chunk in (data[:cut], data[cut:]))
    wire = (f"HTTP/1.1 200 OK\r\nContent-Type: {content_type}\r\nTransfer-Encoding: chunked\r\n\r\n".encode()
            + body + b"0\r\n\r\n")
    sock = Mock()
    sock.makefile.return_value = BufferedReader(BytesIO(wire))
    response = HTTPResponse(sock)
    response.begin()
    return response


def test_inferhub_stream_only_chat_reassembles_answer_without_reasoning(monkeypatch):
    model = "maas-deepseek-v4.1-flash-1214-volcengine"
    finding = {"title": "调用恢复", "hypothesis": "核对失败原因", "suggestion": "验证重试", "evidence_ids": ["E1"]}
    text = json.dumps({"findings": [finding]}, ensure_ascii=False)
    response = _stream_reply(
        {"choices": [{"delta": {"role": "assistant", "reasoning_content": "private"}}]},
        {"choices": [{"delta": {"content": text[:33]}}]},
        {"choices": [{"delta": {"content": text[33:]}, "finish_reason": "stop"}]},
        {"choices": [], "usage": {"completion_tokens": 55}}, "[DONE]")
    http = Mock()
    http.return_value.getresponse.return_value = response
    monkeypatch.setattr(eval_diagnosis, "HTTPConnection", http)
    plan, arms = _experiment(["only"])
    report = _run(plan, arms, inferhub=True, model=model)
    assert report["source"] == "inferhub" and report["route"] == "/v1/chat/completions"
    assert report["model"] == model and report["findings"] == [finding] and "private" not in str(report)
    post = http.return_value.request.call_args
    assert post.args == ("POST", "/v1/chat/completions")
    assert post.kwargs["headers"]["Accept"] == "text/event-stream"
    request = json.loads(post.kwargs["body"])
    assert request["stream"] is True and request["model"] == model
    assert http.call_count == 1 and http.return_value.close.call_count == 1


def test_messages_stream_after_chat_route_error_uses_only_text(monkeypatch):
    response = _stream_reply(
        {"type": "message_start", "message": {}},
        {"type": "content_block_delta", "delta": {"type": "thinking_delta", "thinking": "private"}},
        {"type": "content_block_start", "content_block": {"type": "text", "text": "核"}},
        {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "对"}},
        {"type": "message_delta", "delta": {"stop_reason": "end_turn"}},
        {"type": "message_stop"})
    http = Mock()
    http.return_value.getresponse.side_effect = [Mock(status=405), response]
    monkeypatch.setattr(eval_diagnosis, "HTTPConnection", http)
    assert eval_diagnosis._completion("analyst", "analyze", "{}") == ("/v1/messages", "核对")
    assert http.call_count == 2


@pytest.mark.parametrize("route", ["/v1/chat/completions", "/v1/messages"])
def test_review_after_length_stop_retries_only_the_successful_route_with_more_room(monkeypatch, route):
    model = "maas-deepseek-v4.1-flash-1214-volcengine"
    finding = {"title": "工具调用", "hypothesis": "一次失败", "suggestion": "复核记录", "evidence_ids": ["E1"]}
    answer = json.dumps({"findings": [finding]}, ensure_ascii=False)
    if route == "/v1/messages":
        responses = [Mock(status=404), _stream_reply(
            {"type": "content_block_delta", "delta": {"type": "thinking_delta", "thinking": "private"}},
            {"type": "message_delta", "delta": {"stop_reason": "max_tokens"}}, {"type": "message_stop"}),
            _stream_reply({"type": "content_block_delta", "delta": {"type": "text_delta", "text": answer}},
                          {"type": "message_stop"})]
    else:
        responses = [_stream_reply({"choices": [{"delta": {"reasoning_content": "private"},
                                                  "finish_reason": "length"}]}, "[DONE]"),
                     _stream_reply({"choices": [{"delta": {"content": answer}, "finish_reason": "stop"}]}, "[DONE]")]
    http = Mock()
    http.return_value.getresponse.side_effect = responses
    monkeypatch.setattr(eval_diagnosis, "HTTPConnection", http)
    plan, arms = _experiment(["only"])
    report = _run(plan, arms, inferhub=True, model=model)
    requests = http.return_value.request.call_args_list
    assert len(requests) == len(responses) == http.return_value.close.call_count
    assert [call.args[1] for call in requests[-2:]] == [route, route]
    first, retry = [json.loads(call.kwargs["body"]) for call in requests[-2:]]
    assert first["model"] == retry["model"] == report["model"] == model
    assert first["stream"] is retry["stream"] is True
    assert first["max_tokens"] == 8192 and retry["max_tokens"] == 16384
    assert first["messages"][-1] == retry["messages"][-1]
    assert "1 至 2 项" in str(retry) and "private" not in str(retry)
    assert report["source"] == "inferhub" and report["findings"] == [finding] and report["route"] == route
    assert "只收到推理片段" in report["note"] and "重试成功" in report["note"]
    assert "private" not in str(report) and "model_error" not in report


@pytest.mark.parametrize("second", ["length", "404", "bad_evidence"])
def test_analysis_recovery_is_bounded_and_does_not_accept_partial_or_unverified_output(monkeypatch, second):
    partial = {"choices": [{"delta": {"content": "private partial"}, "finish_reason": "length"}]}
    bad = json.dumps({"findings": [{"evidence_ids": ["E999"]}]})
    last = {"length": _stream_reply(partial, "[DONE]"), "404": Mock(status=404),
            "bad_evidence": _stream_reply({"choices": [{"delta": {"content": bad}}]}, "[DONE]")}[second]
    http = Mock()
    http.return_value.getresponse.side_effect = [_stream_reply(partial, "[DONE]"), last]
    monkeypatch.setattr(eval_diagnosis, "HTTPConnection", http)
    plan, arms = _experiment(["only"])
    report = _run(plan, arms, inferhub=True, model="analyst")
    assert report["source"] == "rules" and report["findings"] and http.call_count == 2
    assert "private partial" not in str(report) and "private partial" not in str(http.return_value.request.call_args)
    error = report["model_error"]
    assert "正文已丢弃" in error and "8,192" in error and "16,384" in error
    assert "重试一次" in error and "重试成功" not in error
    if second == "length":
        assert error.count("截断标记") == 2
    else:
        assert ("HTTP 404" if second == "404" else "证据编号") in error


@pytest.mark.parametrize(("events", "error"), [
    ([{"choices": [{"delta": {"content": "partial"}}]}], "中断"),
    ([{"error": {"message": "private"}}], "流式响应中返回错误"),
    (["bad data", "[DONE]"], "格式"),
    ([{"choices": [{"delta": {"reasoning_content": "private"}}]}, "[DONE]"], "未返回分析正文"),
])
def test_invalid_stream_never_retries_or_claims_success(monkeypatch, events, error):
    http = Mock()
    http.return_value.getresponse.return_value = _stream_reply(*events)
    monkeypatch.setattr(eval_diagnosis, "HTTPConnection", http)
    plan, arms = _experiment(["only"])
    result = _run(plan, arms, inferhub=True, model="chosen-model")
    assert result["source"] == "rules" and error in result["model_error"]
    assert "private" not in str(result) and http.call_count == 1
    http.return_value.close.assert_called_once()


@pytest.mark.parametrize("status", [401, 403, 429, 500])
def test_inferhub_does_not_switch_apis_for_auth_throttling_or_server_errors(monkeypatch, status):
    http = Mock()
    http.return_value.getresponse.return_value = Mock(status=status)
    monkeypatch.setattr(eval_diagnosis, "HTTPConnection", http)
    plan, arms = _experiment(["only"])
    result = _run(plan, arms, inferhub=True, model="chosen-model")
    assert f"HTTP {status}" in result["model_error"] and http.call_count == 1


def test_inferhub_reports_structured_model_not_found_without_echoing_body(monkeypatch):
    http = Mock()
    missing = Mock(status=404)
    missing.getheader.return_value = "application/json; charset=utf-8"
    missing.read.return_value = b'{"error":{"code":"model_not_found","message":"private details"}}'
    http.return_value.getresponse.side_effect = [missing, Mock(status=404)]
    monkeypatch.setattr(eval_diagnosis, "HTTPConnection", http)
    plan, arms = _experiment(["only"])
    result = _run(plan, arms, inferhub=True, model="chosen-model")
    assert "model_not_found" in result["model_error"] and "private details" not in str(result)
    assert result["model_error"].count("HTTP 404") == 2 and http.call_count == 2


def test_inferhub_rejects_oversized_stream_even_for_keepalives(monkeypatch):
    monkeypatch.setattr("ases.eval_inferhub._STREAM_LIMIT", 10)
    http = Mock()
    http.return_value.getresponse.return_value = _stream_reply("[DONE]")
    monkeypatch.setattr(eval_diagnosis, "HTTPConnection", http)
    with pytest.raises(ValueError, match="读取上限"):
        eval_diagnosis._completion("analyst", "analyze", "{}")
    assert http.call_count == 1


def test_inferhub_uses_loopback_and_fixed_vocabulary_facts_only(monkeypatch):
    plan, arms = _experiment(["private-task-name"])
    client = Mock()
    client.tests.return_value = [{"name": "private tests", "outcome": "fail"}]
    traces = {"full": {(1, "200"): {"turns": 7, "errors": 1, "tools": {"private input": 3}, "abilities": {}}}}
    finding = {"title": "工具错误", "hypothesis": "调用未能恢复", "suggestion": "比较恢复策略",
               "evidence_ids": ["E1"]}
    response = Mock(status=200)
    response.read.side_effect = [
        json.dumps({"data": [{"id": "embedding-1"}, {"id": "company/test-chat"}]}).encode(),
        json.dumps({"choices": [{"message": {"content": json.dumps({"findings": [finding]})}}]}).encode()]
    http = Mock()
    http.return_value.getresponse.return_value = response
    monkeypatch.setattr(eval_diagnosis, "HTTPConnection", http)
    report = _run(plan, arms, traces, client=client, inferhub=True)
    assert report["source"] == "inferhub" and report["findings"] == [finding]
    assert all(call.args == ("127.0.0.1", 8787) for call in http.call_args_list)
    get, post = http.return_value.request.call_args_list
    assert get.args == ("GET", "/v1/models") and post.args == ("POST", "/v1/chat/completions")
    assert "Authorization" not in post.kwargs["headers"]
    sent = json.loads(post.kwargs["body"])
    assert sent["model"] == "company/test-chat" and sent["stream"] is True
    assert "private" not in str(sent)
    assert json.loads(sent["messages"][1]["content"])["E1"] == report["evidence"][0]["facts"]
    assert http.return_value.close.call_count == 2


@pytest.mark.parametrize("reply", [ConnectionRefusedError(), {}, {"choices": [{"message": {"content":
    '{"findings":[{"title":"x","hypothesis":"y","suggestion":"z","evidence_ids":["E99"]}]}'}}]}])
def test_no_model_or_unverifiable_references_retain_the_local_diagnosis(monkeypatch, reply):
    plan, arms = _experiment(["only"])
    proxy = Mock(side_effect=[reply])
    monkeypatch.setattr(eval_diagnosis, "_inferhub", proxy)
    result = _run(plan, arms, inferhub=True, model="chosen-model")
    assert proxy.call_count == 1 and proxy.call_args.args[0] == "/v1/chat/completions"
    assert result["source"] == "rules" and result["findings"][0]["evidence_ids"] == ["E1", "E2"]
    assert "InferHub" in result["note"]
    expected = "无法连接" if isinstance(reply, Exception) else "证据编号" if reply else "格式"
    assert expected in result["note"]


_ADDRESS = "Supply OPENAI_BASE_URL, ANTHROPIC_BASE_URL or provider.options.baseURL"


def _smoke():
    plan, arms = _experiment(["private-case"])
    plan.update(key="smoke", formal=False, arms=plan["arms"][1::-1],
                comparisons=[{"key": "north", "left": 0, "right": 1}])
    arms = arms[1::-1]
    for arm in arms:
        arm["rounds"][0]["attempts"][0].update(status="failed", agent_exit=1, duration_seconds=56)
    terminal = {"type": "result", "subtype": "error_during_execution", "is_error": True,
                "result": _ADDRESS, "duration_ms": 1, "duration_api_ms": 0, "num_turns": 0,
                "usage": {"input_tokens": 0, "output_tokens": 0}, "session_id": "private-session",
                "ases": {"calls": {"main": 0, "expert": 0, "consult": 0, "private-role": 0}}}
    trace = eval_trace.parse(json.dumps(terminal) + " ases-agent: " + _ADDRESS)["summary"]
    return plan, arms, {"full": {(1, "200"): trace}}


@pytest.mark.parametrize("source, expected", [
    ("default", "已从 OpenCode 默认配置读取模型服务地址"),
    ("no_default_file", "没有找到 OpenCode 默认配置文件"),
    ("provider_not_found", "未匹配到所选 provider"),
    ("no_base_url", "匹配的 provider 缺少 options.baseURL"),
    ("private-value", None),
])
def test_provider_diagnostics_expose_only_known_states(source, expected):
    event = {"type": "result", "ases": {"opencode_config": source}}
    summary = eval_trace.parse(json.dumps(event))["summary"]
    facts = []
    eval_diagnosis._trace_facts(summary, facts)
    if expected:
        assert expected in "".join(facts)
    else:
        assert "opencode_config" not in summary["ases"]
        assert source not in str(summary) and source not in "".join(facts)
        assert "默认配置" not in "".join(facts)


def test_smoke_terminal_error_beats_exit_code_and_platform_timing_and_does_not_blame_peer():
    plan, arms, traces = _smoke()
    report = _run(plan, arms, traces)
    assert report["total_failures"] == 2 and "同一启动错误" not in report["summary"]
    first, other = report["evidence"]
    assert first["arm"] == 0 and other["arm"] == 1
    facts = "".join(first["facts"])
    assert all(s in facts for s in (_ADDRESS, "平台记录时长 56 秒", "程序耗时 1 毫秒", "API 耗时 0 毫秒",
                                    "主控 0 次", "输入（含缓存） 0 Token", "agent_exit 为 1"))
    assert "原生 OpenCode" in "".join(other["facts"]) and _ADDRESS not in "".join(other["facts"])
    confirmed, unknown = report["findings"]
    assert confirmed["confirmed"] and confirmed["evidence_ids"] == ["E1"]
    assert not unknown["confirmed"] and unknown["evidence_ids"] == ["E2"]
    comparison = experiment_metrics(plan, arms, traces)["comparisons"][0]
    assert comparison["pairs"] == comparison["ties"] == 0
    assert all(comparison[k] is None for k in ("delta", "time_ratio", "token_ratio", "cost_ratio"))
    a, b = comparison["single_task"]["arms"]
    assert a["seconds"] == b["seconds"] == 56 and a["duration_ms"] == 1 and a["duration_api_ms"] == 0
    assert a["startup_code"] == "missing_base_url" and not b["startup_code"]
    assert a["execution_failed"] and b["execution_failed"]


def test_smoke_only_group_matching_terminal_errors_and_keep_them_when_analysis_fails(monkeypatch):
    plan, arms, traces = _smoke()
    event = {"type": "error", "error": {"data": {"message": _ADDRESS}}}
    traces["reference"] = {(1, "100"): eval_trace.parse(json.dumps(event))["summary"]}
    http = Mock()
    http.return_value.getresponse.return_value.status = 404
    monkeypatch.setattr(eval_diagnosis, "HTTPConnection", http)
    report = _run(plan, arms, traces, inferhub=True, model="analyst")
    assert report["source"] == "rules" and "同一启动错误" in report["summary"]
    assert "事后分析" in report["note"] and "404" in report["note"]
    assert report["attempted_model"] == "analyst"
    assert "model_not_found" not in report["model_error"]
    for path in ("/v1/chat/completions", "/v1/messages"):
        assert path + " 返回 HTTP 404" in report["model_error"]
    assert len(report["findings"]) == 1 and report["findings"][0]["evidence_ids"] == ["E1", "E2"]
    assert http.call_count == 2


@pytest.mark.parametrize("extra", [{"is_error": False}, {"num_turns": 1}, {"duration_api_ms": 9},
                                   {"result": _ADDRESS + " private"}, {"result": {"message": _ADDRESS}},
                                   {"usage": {"output_tokens": 1}}, {"ases": {"calls": {"main": 1}}}])
def test_only_exact_terminal_startup_errors_are_recognized(extra):
    event = {"type": "result", "is_error": True, "result": _ADDRESS, **extra}
    summary = eval_trace.parse(json.dumps(event))["summary"]
    assert "startup_code" not in summary and "private" not in str(summary)
    assistant = {"type": "assistant", "message": {"content": _ADDRESS}}
    assert "startup_code" not in eval_trace.parse(json.dumps(assistant))["summary"]


def test_smoke_messages_fallback_preserves_confirmed_facts_and_keeps_raw_text_local(monkeypatch):
    plan, arms, traces = _smoke()
    finding = {"title": "unsupported", "hypothesis": "inference", "suggestion": "test", "evidence_ids": ["E1"]}
    second = Mock(status=200)
    second.read.return_value = json.dumps({"content": [
        {"type": "text", "text": json.dumps({"findings": [finding]})}], "stop_reason": "end_turn"}).encode()
    http = Mock()
    http.return_value.getresponse.side_effect = [Mock(status=404), second]
    monkeypatch.setattr(eval_diagnosis, "HTTPConnection", http)
    report = _run(plan, arms, traces, inferhub=True, model="analyst")
    chat, messages = http.return_value.request.call_args_list
    assert chat.args[1] == "/v1/chat/completions" and messages.args[1] == "/v1/messages"
    assert messages.kwargs["headers"]["anthropic-version"] == "2023-06-01"
    one, two = [json.loads(call.kwargs["body"]) for call in (chat, messages)]
    assert two["stream"] is one["stream"] is True and two["model"] == one["model"] == "analyst"
    assert two["messages"] == one["messages"][1:] and two["system"] == one["messages"][0]["content"]
    assert json.loads(two["messages"][0]["content"]) == {row["id"]: row["facts"] for row in report["evidence"]}
    assert "private" not in str(two) and "同因" in two["system"]
    assert report["source"] == "inferhub" and report["route"] == "/v1/messages"
    assert report["findings"][0]["confirmed"] and "unsupported" not in str(report)


def test_scout_timeout_and_failed_tests_have_independent_evidence():
    plan, arms, _ = _smoke()
    for arm in arms:
        arm["rounds"][0]["attempts"][0]["tool_calls"] = 0
    arms[1]["rounds"][0]["attempts"][0].update(status="done", agent_exit=0, resolved=False)
    event = {"type": "result", "is_error": True, "subtype": "error_during_execution", "num_turns": 0,
             "result": "OpenCode scout timed out after 300s", "duration_ms": 304621,
             "ases": {"opencode": "scout", "opencode_status": "failed", "opencode_steps": 17,
                      "calls": {"opencode": 19, "main": 0}, "rejected": 0}}
    trace = eval_trace.parse(json.dumps(event) + " ases-agent: ignored")["summary"]
    traces = {"full": {(1, "200"): {**trace, "tools": {"opencode_read": 32, "opencode_glob": 10}}},
              "reference": {(1, "100"): {"turns": 80, "errors": 1, "tools": {"opencode_read": 92}}}}
    client = Mock()
    client.tests.return_value = [{"passed": i not in (6, 38, 47, 59, 80, 100)} for i in range(1, 1080)]
    report = _run(plan, arms, traces, client=client)
    a, b = report["findings"]
    assert a["confirmed"] and a["title"] == "OpenCode 只读探查超时" and a["evidence_ids"] == ["E1"]
    assert b["title"] == "判题用例未通过" and b["evidence_ids"] == ["E2"]
    facts = "".join(report["evidence"][0]["facts"])
    assert all(s in facts for s in ("300 秒", "17 步", "ASES 解题阶段记录 0 轮", "未进入 ASES 主控", "OpenCode 19 次", "42 次"))
    assert "6、38、47、59、80、100" in "".join(report["evidence"][1]["facts"])
    comparison = experiment_metrics(plan, arms, traces)["comparisons"][0]
    cells = comparison["single_task"]["arms"]
    assert [(c["tool_calls"], c["tool_calls_source"]) for c in cells] == [(42, "trace"), (92, "trace")]
    assert cells[0]["scout_timeout_s"] == 300 and cells[1]["scout_timeout_s"] is None
    assert comparison["pairs"] == 0 and comparison["time_ratio"] is comparison["token_ratio"] is None


def test_exit_124_without_log_is_not_a_confirmed_scout_timeout_or_zero_usage():
    plan, arms, _ = _smoke()
    row = arms[0]["rounds"][0]
    row["attempts"][0].update(agent_exit=124, tool_calls=0, duration_seconds=None)
    row["reads"] = [{"attempt": "100", "code": "empty_log"},
                    {"attempt": "200", "code": "missing_log", "patch": "nonempty", "text": "private-output"}]
    arms[1]["rounds"][0]["attempts"][0].update(status="done", agent_exit=0, resolved=True, tokens_total=425395)
    traces = {"reference": {(1, "100"): {"input_tokens": 356653, "cached_tokens": 10454528,
                                         "total_input_tokens": 10811181, "output_tokens": 68742}}}
    client = Mock()
    client.rounds.return_value = EvalContent(b'[{"request":{"body":"private-input"},"response":"private-output"}]',
                                            None, False)
    report = _run(plan, arms, traces, client=client)
    client.rounds.assert_called_once_with(91, "200")
    assert "2/2 组平台记录、1/2 组轨迹摘要" in report["summary"] and report["total_failures"] == 1
    finding, = report["findings"]
    assert "疑似外层超时" in finding["title"] and not finding["confirmed"]
    assert "300 秒" not in str(report) and "private-" not in str(report["evidence"][0]["facts"])
    failure = next(r for r in report["evidence"] if r["arm"] == 0)
    facts = "".join(failure["facts"])
    assert failure["no_trace"] and "agent_exit 为 124" in facts and "未列出做题日志" in facts
    assert "当前补丁非空" in facts and "1 条请求记录" in facts and "内容为空" not in facts
    assert "private-output" not in str(report) and "private-input" not in str(report)
    comparison = experiment_metrics(plan, arms, traces)["comparisons"][0]
    a, b = comparison["single_task"]["arms"]
    assert a["exit_124"] and a["missing_log"] and not a["scout_timeout_s"]
    assert a["tool_calls"] is a["tool_calls_source"] is a["tokens"] is a["seconds"] is None
    assert b["passed"] and b["platform_tokens"] == 425395 and b["trace_tokens"] == 10879923
    assert not comparison["pairs"] and comparison["token_ratio"] is comparison["time_ratio"] is None


@pytest.mark.parametrize("read, message", [
    ("empty_log", "内容为空"), ("list_error", "清单读取失败"), ("download_error", "下载失败"),
    ("historical_only", "历史做题日志"), ("clipped", "超出下载上限"), ("private-field", "轨迹摘要暂缺"),
])
def test_missing_trace_uses_only_known_readback_states_and_does_not_probe_other_exits(read, message):
    plan, arms, _ = _smoke()
    row = arms[0]["rounds"][0]
    row["attempts"][0].update(agent_exit=143, tool_calls=7)
    row["reads"] = [{"attempt": "200", "code": read}, {"attempt": "100", "code": "missing_log"}]
    client = Mock()
    report = _run(plan, arms, client=client)
    client.rounds.assert_not_called()
    facts = "".join(report["evidence"][0]["facts"])
    assert message in facts and "private-field" not in facts and "未列出做题日志" not in facts
    assert "超时" not in report["findings"][0]["title"]
    cell = experiment_metrics(plan, arms, {})["comparisons"][0]["single_task"]["arms"][0]
    assert not cell["exit_124"] and not cell["missing_log"] and cell["tool_calls"] == 7


@pytest.mark.parametrize("result, message", [
    (EvalContent(b"[]", None, False), "不能据此认定没有模型请求"),
    (EvalContent(b'[{"request":', None, True), "超出预览上限"),
    (EvalContent(b'[{"other":"private-content"}]', None, False), "格式无法核实"),
    (EvalContent(b"invalid", None, False), "未能读取"),
    (EvalPlatformError("private-content"), "未能读取"),
])
def test_exit_124_rounds_does_not_guess_from_unavailable_or_partial_records(result, message):
    client = Mock()
    client.rounds.side_effect = [result]
    fact = eval_diagnosis._rounds_fact(client, 91, "200")
    assert message in fact and "private-content" not in fact and "条请求记录" not in fact


def test_exit_124_does_not_override_a_confirmed_program_error():
    plan, arms, traces = _smoke()
    arms[0]["rounds"][0]["attempts"][0]["agent_exit"] = 124
    client = Mock()
    report = _run(plan, arms, traces, client=client)
    client.rounds.assert_not_called()
    assert report["findings"][0]["confirmed"] and "缺少模型服务地址" in report["findings"][0]["title"]


def test_scout_timeout_requires_exact_terminal_evidence():
    ases = {"opencode": "scout", "opencode_status": "failed"}
    msg = "OpenCode scout timed out after 300s"
    event = {"type": "result", "is_error": True, "duration_ms": 304621, "ases": ases}
    for row in (event, dict(event, result=msg + " private"), dict(event, result=msg, is_error=False),
                dict(event, result=msg, ases={**ases, "opencode": "native"}),
                dict(event, result=msg, ases={**ases, "timed_out": True})):
        assert "scout_timeout_s" not in eval_trace.parse(json.dumps(row))["summary"]["ases"]
    row = {"type": "error", "error": {"data": {"message": msg}}, "ases": ases}
    assert eval_trace.parse(json.dumps(row))["summary"]["ases"]["scout_timeout_s"] == 300


def test_timeout_with_sigterm_and_repeated_reasoning_loss_checks_worker_and_measured_cost():
    plan, arms, _ = _smoke()
    arms[0]["rounds"][0]["attempts"][0].update(agent_exit=124, meta={"failure": "timeout"})
    arms[1]["rounds"][0]["attempts"][0].update(status="done", resolved=True, agent_exit=0)
    event = {"type": "result", "is_error": True, "result": "Attempt stopped by SIGTERM",
             "duration_ms": 4797162, "duration_api_ms": 5188547,
             "ases": {"opencode": "scout", "opencode_status": "succeeded", "calls": {"main": 125},
                      "output_cutoffs": 29, "reasoning_cutoffs": 29, "resumed_after_cutoff": 29}}
    trace = eval_trace.parse_records([event])["summary"]
    traces = {"full": {(1, "200"): trace}}
    client = Mock()
    client.run_log.return_value = EvalContent(b"sh -c timeout -s TERM -k 30 4800 /usr/local/bin/opencode run private", None, False)
    report = _run(plan, arms, traces, client=client)
    client.run_log.assert_called_once_with(91)
    client.rounds.assert_not_called()
    finding, = report["findings"]
    assert "超时" in finding["title"] and "SIGTERM" in finding["title"] and finding["confirmed"]
    assert "23.2%" in finding["hypothesis"] and "共等待" not in finding["hypothesis"]
    assert "4800 秒限时" in str(report["evidence"]) and "private" not in str(report["evidence"][0]["facts"])
    row = experiment_metrics(plan, arms, traces)["comparisons"][0]["single_task"]["arms"][0]
    assert row["platform_timeout"] and row["sigterm"] and row["exit_124"]
    trace["ases"].update(reasoning_wait_ms=100100, reasoning_output_tokens=123456)
    finding, = _run(plan, arms, traces)["findings"]
    assert "100.1 秒" in finding["hypothesis"] and "123456 输出 Token" in finding["hypothesis"]


def test_terminal_sigterm_is_different_from_scout_timeout_or_quoted_output():
    plan, arms, _ = _smoke()
    arms[0]["rounds"][0]["attempts"][0]["agent_exit"] = 124
    event = {"type": "result", "is_error": True, "result": "Attempt stopped by SIGTERM",
             "ases": {"opencode": "scout", "opencode_status": "succeeded", "calls": {"main": 1}}}
    trace = eval_trace.parse(json.dumps(event))["summary"]
    client = Mock()
    report = _run(plan, arms, {"full": {(1, "200"): trace}}, client=client)
    assert "SIGTERM" in report["findings"][0]["title"] and report["findings"][0]["confirmed"]
    assert "只读探查已成功完成" in str(report["evidence"])
    client.run_log.assert_not_called()
    client.rounds.assert_not_called()
    for change in ({"is_error": False}, {"result": "quoted Attempt stopped by SIGTERM"}, {"type": "user"}):
        assert "sigterm" not in eval_trace.parse(json.dumps(event | change))["summary"]


@pytest.mark.parametrize("observation, clue", [
    ("The model reply was truncated at the output limit. Use smaller tool arguments", "达到上限而被截断"),
    ("Malformed or truncated JSON in tool arguments", "工具参数 JSON 无法解析"),
    ("The upstream model gateway returned HTTP 503. Retry the previous action", "网关返回 HTTP 503"),
    ("The reply was prose without an action", "只有文字"),
    ("Unknown tool name\n2 additional tool call(s) were not run. Call one function per turn.", "工具名"),
    ("private reply containing HTTP 503", "停止条件"),
])
def test_solver_stop_after_scout_only_exports_fixed_evidence(observation, clue):
    plan, arms, _ = _smoke()
    arms[0]["rounds"][0]["attempts"][0]["meta"] = {"failure": "agent", "other": "private"}
    event = {"type": "result", "is_error": True, "subtype": "error_during_execution", "num_turns": 56,
             "result": f"8 consecutive unusable model replies. Last observation: {observation}. "
                       "Call exactly one listed function per turn. Use done when the task is complete.",
             "ases": {"opencode": "scout", "opencode_status": "succeeded", "opencode_steps": 6,
                      "scout_handoff": "rounds", "calls": {"main": 56}, "window": 200000, "unmetered": 0,
                      "max_delivered_tokens": 112612, "retrievals": 12, "retrieval_hits": 0,
                      "expansions": 2, "unused_expansions": 2}}
    summary = eval_trace.parse_records([event])["summary"]
    report = _run(plan, arms, {"full": {(1, "200"): summary}})
    finding = report["findings"][0]
    facts = "".join(report["evidence"][0]["facts"])
    assert finding["confirmed"] and "连续 8 轮" in finding["title"]
    assert all(s in facts for s in (clue, "主控 56 次", "只读探查已成功", "取回原文 12 次", "meta.failure=agent"))
    assert all(s not in facts for s in ("命中 0 次", "没用上", "private"))
    if "private" in observation:
        assert "HTTP 503" not in facts and "private" not in str(summary)


@pytest.mark.parametrize("message, code", [("Step limit reached", "step_limit"),
                                           ("Model call limit reached", "call_limit")])
def test_solver_limit_needs_evidence_from_a_failed_end_event(message, code):
    event = {"type": "error", "error": {"data": {"message": message}}}
    summary = eval_trace.parse_records([event])["summary"]
    assert eval_diagnosis._trace_facts(summary, []) == code
    assert "stop_code" not in eval_trace.parse_records([event, {"type": "result", "is_error": False, "result": message}])["summary"]
    assert "stop_code" not in eval_trace.parse_records([{"type": "result", "is_error": True, "result": "quote " + message}])["summary"]


def test_saved_smoke_summary_reconciles_only_passed_execution_warnings_once():
    report = {"total_failures": 2, "summary": "2 组未通过或执行出错。",
              "evidence": [{"id": "E1", "passed": True, "execution_failed": True},
                           {"id": "E2", "passed": False, "execution_failed": False}],
              "findings": [{"title": "解题步数达到上限", "hypothesis": "Step limit reached",
                            "confirmed": True, "evidence_ids": ["E1"]}]}
    eval_diagnosis.reconcile_smoke_grades(report)
    eval_diagnosis.reconcile_smoke_grades(report)
    assert report["total_failures"] == 1 and "平台判题通过 1 组" in report["summary"]
    assert report["findings"][0]["title"] == "判题通过 · 解题步数达到上限"


def test_step_limit_pass_reports_execution_warning_separately_from_failed_grades():
    plan, arms, _ = _smoke()
    arms[0]["rounds"][0]["attempts"][0].update(status="done", resolved=True, agent_exit=1)
    arms[1]["rounds"][0]["attempts"][0].update(status="done", resolved=False, agent_exit=0)
    trace = eval_trace.parse_records([{"type": "result", "is_error": True, "result": "Step limit reached",
                                       "num_turns": 200}])["summary"]
    client = Mock()
    client.tests.return_value = [{"passed": i >= 6} for i in range(1079)]
    result = _run(plan, arms, {"full": {(1, "200"): trace}}, client=client)
    assert result["total_failures"] == 1 and "平台判题通过 1 组" in result["summary"]
    assert "2 组未通过" not in result["summary"]
    passed = next(row for row in result["evidence"] if row["arm"] == 0)
    assert passed["passed"] and passed["execution_failed"] and "agent_exit 为 1" in "".join(passed["facts"])
    assert any("判题通过 · 解题步数达到上限" in finding["title"] for finding in result["findings"])
    assert any("判题用例未通过" in finding["title"] for finding in result["findings"])
    client.tests.assert_called_once_with(90, "100")


def test_step_limit_summary_reports_tail_without_paths_commands_or_guessed_actions():
    plan, arms, _ = _smoke()
    arms[1]["rounds"][0]["attempts"][0].update(status="done", resolved=True, agent_exit=0)
    items = ["opencode_read", "Edit", "Read", "Bash", "private-name", "Read", "Bash"]
    events = [{"type": "tool_use", "id": str(i), "name": item,
               "input": {"command" if item == "Bash" else "file": "private-data", "scratchpad": str(i)}}
              for i, item in enumerate(items)]
    events.append({"type": "result", "is_error": True, "result": "Step limit reached", "num_turns": 200,
                   "ases": {"closing_turns": 60, "output_cutoffs": 14, "reasoning_cutoffs": 12,
                            "resumed_after_cutoff": 14, "reasoning_wait_ms": 1163986, "calls": {"main": 200}}})
    parsed = eval_trace.parse_records(events)
    markers = eval_diagnosis.trace_markers(parsed)
    assert "private" not in str(markers) and markers["step_repeats"] == 2
    summary = {**parsed["summary"], **markers, "patch": "nonempty"}
    finding, = _run(plan, arms, {"full": {(1, "200"): summary}})["findings"]
    text = finding["hypothesis"]
    assert "200 步" in text and "提醒收尾 60 轮" in text and "当前补丁非空" in text
    assert "12 次仅产生推理" in text and "1164.0 秒" in text
    assert "Edit → Read → Bash → 其他工具 → Read → Bash" in text and "其中 2 次" in text
    assert "private" not in text and "opencode_read" not in text and "最近一次检测到" not in text
    summary["ases"].update(step_limit=200, last_change_step=174, step_closing_turns=40)
    finding, = _run(plan, arms, {"full": {(1, "200"): summary}})["findings"]
    assert "200/200" in finding["hypothesis"] and "第 174 步" in finding["hypothesis"]


def test_scout_success_does_not_identify_solver_error_or_prove_platform_success():
    plan, arms, _ = _smoke()
    event = {"type": "result", "is_error": True, "result": "private unknown error",
             "ases": {"opencode": "scout", "opencode_status": "succeeded", "calls": {"main": 48}}}
    for error, title in [(True, "探查完成后执行失败"), (False, "程序报告成功")]:
        summary = eval_trace.parse_records([event | {"is_error": error}])["summary"]
        report = _run(plan, arms, {"full": {(1, "200"): summary}})
        assert title in report["findings"][0]["title"]
        assert "private unknown error" not in str(report)
        assert report["findings"][0]["confirmed"] is not error


@pytest.mark.parametrize("code, tag", [(124, "timeout"), (125, "orphan"), (130, "infra"), (131, "canceled")])
def test_only_known_platform_failure_tags_are_evidence(code, tag):
    plan, arms, _ = _smoke()
    attempt = arms[0]["rounds"][0]["attempts"][0]
    attempt.update(agent_exit=code, meta={"failure": tag})
    finding = _run(plan, arms)["findings"][0]
    assert finding["confirmed"] and f"meta.failure={tag}" in finding["hypothesis"]
    attempt["meta"]["failure"] = "private-tag"
    report = _run(plan, arms)
    assert "private-tag" not in str(report) and not report["findings"][0]["confirmed"]


def test_only_verified_streak_categories_explain_the_eight_main_replies():
    row = {"type": "result", "is_error": True, "num_turns": 57,
           "result": "8 consecutive unusable model replies. Last observation: "
                     "The model reply was truncated at the output limit. Use smaller tool arguments",
           "ases": {"unusable_tail": ["prose", "tool_json", "other"] + ["output_limit"] * 5,
                    "output_cutoffs": 5, "resumed_after_cutoff": 0, "recovery_expert": 1}}
    facts = []
    assert eval_diagnosis._trace_facts(eval_trace.parse_records([row])["summary"], facts) == "unusable_output_limit"
    history = next(fact for fact in facts if "末 8 轮" in fact)
    assert "只有文字" in history and "JSON 无法解析" in history and history.count("达到上限而被截断") == 5
    assert "自动发起" in str(facts)
    for invalid in (["private"] * 8, ["prose"] * 9, [{}] * 8, ["prose"] * 7, ["prose"] * 8, None):
        row["ases"]["unusable_tail"] = invalid
        summary = eval_trace.parse_records([row])["summary"]
        facts = []
        eval_diagnosis._trace_facts(summary, facts)
        assert "未取得完整的逐轮原因" in str(facts) and "末 8 轮" not in str(facts)
        assert "private" not in str(summary)


def test_opening_facts_distinguish_regions_evidence_and_concurrency():
    row = {"type": "result", "is_error": True,
           "ases": {"opening_regions": 5, "opening_replies": 4, "opening_evidence": 3,
                    "opening_peak": 2, "opening_tokens": 321, "opening_ms": 123,
                    "opening_detail": "untrusted text", "calls": {"main": 1, "expert": 5}}}
    trace = eval_trace.parse_records([row])["summary"]
    facts = []
    eval_diagnosis._trace_facts(trace, facts)
    assert all(label in str(facts) for label in ("5 个区域", "4 个区域", "3 个区域", "并发峰值为 2", "321 Token"))
    assert "untrusted text" not in str(facts) + str(trace)


def test_distinguish_eight_reasoning_stops_from_one_confirmed_length_stop():
    plan, arms, _ = _smoke()
    record = {"type": "result", "is_error": True, "num_turns": 57,
              "result": "8 consecutive unusable model replies. Last observation: "
                        "The model reached the output limit with reasoning only and no action",
              "ases": {"output_cutoffs": 8, "reasoning_cutoffs": 8, "extended_output": 32768,
                       "unusable_tail": ["reasoning_limit"] * 8, "calls": {"main": 57}}}
    summary = eval_trace.parse_records([record])["summary"]
    report = _run(plan, arms, {"full": {(1, "200"): summary}})
    finding = report["findings"][0]
    assert finding["confirmed"] and "连续 8 轮在推理阶段" in finding["title"]
    assert "32768 Token" in str(report["evidence"]) and "没有产生正文或工具调用" in finding["hypothesis"]
    del summary["ases"]["unusable_tail"]
    finding = _run(plan, arms, {"full": {(1, "200"): summary}})["findings"][0]
    assert "最后一轮" in finding["hypothesis"] and "末 8 轮" not in finding["hypothesis"]
