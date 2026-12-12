import json
from unittest.mock import Mock

import pytest

from ases import eval_diagnosis, eval_trace
from ases.eval_metrics import experiment_metrics
from ases.eval_platform import EvalPlatformError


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
    assert sent["model"] == "company/test-chat" and sent["stream"] is False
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
