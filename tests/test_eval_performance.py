"""Paired review contract. The fixtures are synthetic counters, never prompt bodies."""

import json
from io import BytesIO
from unittest.mock import Mock
from zipfile import ZipFile

import pytest

from ases import eval_archive, eval_diagnosis, eval_iteration, eval_metrics, eval_profile_inputs, eval_report, eval_share, eval_trace


class Platform:
    def __init__(self):
        self.fetched = []

    def artifacts(self, eid, aid):
        return [{"id": 2, "kind": "grade"}, {"id": 1, "kind": "agent_log"},
                {"id": 3, "kind": "grade", "historical": True}]

    def tests(self, eid, aid):
        return [{"status": "failed", "name": "private-test"}]

    def model_io(self, eid, aid):
        return ["turns.json", "turns-incremental.json"]

    def review_json(self, eid, record, *, aid, item):
        self.fetched.append((eid, record, item))
        if record == "artifacts":
            grade = {"tests_status": {"FAIL_TO_PASS": {"success": 79 if eid == 11 else 73,
                                                       "failure": 0 if eid == 11 else 6},
                                      "PASS_TO_PASS": {"success": 1000, "failure": []}}}
            return grade
        else:
            assert item == "turns-incremental.json"
            return {"turns": [{"request": {"model": "private-model"},
                               "response": {"choices": [{"finish_reason": "length", "message": {
                                   "content": None, "reasoning_content": "private-detail"}}]}}]}


def pair():
    configs, arms, traces = [], [], {}
    for i in range(2):
        key = "large" if i else "full"
        configs.append({"name": "OpenCode" if i else "ASES", "opencode": "native" if i else "scout",
                        "abilities": [], "key": key, "window": 1000000 if i else 200000})
        info = {"opencode": configs[i]["opencode"], "opencode_version": "1.19.6", "opencode_status": "succeeded",
                "opencode_steps": 6, "abilities": [], "requested_window": configs[i]["window"],
                "window": configs[i]["window"], "max_delivered_tokens": 138994 if i else 165679,
                "unmetered": 0, "rejected": 0,
                "calls": {"main": 0 if i else 200, "opencode": 73 if i else 7, "expert": 0 if i else 5, "consult": 0}}
        if not i:
            info.update(reasoning_cutoffs=12, reasoning_wait_ms=1163986, reasoning_output_tokens=196608,
                        opening_ms=135269, opening_tokens=765377, opening_calls=5, opening_regions=5, opening_peak=5,
                        opening_replies=3, opening_evidence=2, closing_turns=60, focused_turns=48, output_cutoffs=14,
                        retrievals=28, repeat_retrievals=2, retrieval_tokens=35940, retrieval_hits=0,
                        board_claims=6, reviewed_claims=0)
        event = {"type": "result", "is_error": not i, "subtype": "success" if i else "error_max_turns",
                 "result": "ok" if i else "Step limit reached", "duration_ms": 1034071 if i else 4435209,
                 "duration_api_ms": 632676 if i else 4755711, "ases": info,
                 "usage": {"input_tokens": 281674 if i else 2027140, "output_tokens": 56774 if i else 584220,
                           "cache_read_input_tokens": 5987072 if i else 14961408, "cache_creation_input_tokens": 0}}
        stats = eval_trace.parse_records([event])["summary"]
        stats["tools"] = {"Read": 71 if i else 204}
        traces[key] = {(1, str(20 + i)): stats}
        attempt = {"id": 20 + i, "status": "done", "short_id": "private-task", "resolved": not i,
                   "duration_seconds": 1336 if i else 5145, "agent_exit": 0 if i else 1,
                   "tokens_total": 338448 if i else 2611360}
        arms.append({"id": key, "status": "done", "abilities": [], "rounds": [
            {"rep": 1, "evaluation_id": 11 + i, "attempts": [attempt]}]})
    plan = {"key": "smoke", "tasks": ["private-task"], "repeats": [1], "arms": configs, "opencode_version": "1.19.6",
            "comparisons": [{"key": "north", "left": 0, "right": 1}]}
    return plan, arms, traces


def review(plan, arms, traces, **kwargs):
    return eval_diagnosis.diagnose(plan, arms, traces, metrics=eval_metrics.experiment_metrics(plan, arms, traces), **kwargs)


def test_passing_step_stop_has_attributable_costs_technical_actions_and_portable_evidence():
    client = Platform()
    d = review(*pair(), client=client)
    panel, = d["performance"]["panels"]
    left, right = panel["rows"]
    assert left["verified"] and right["verified"] and left["passed"] and left["failed"] and not right["passed"]
    assert left["requests"] == 212 and right["requests"] == 73
    assert left["scores"]["f2p"] == [79, 79] and right["scores"]["f2p"] == [73, 79]
    assert left["scores"]["p2p"] == [1000, 1000] and left["total"] == 17572768
    assert left["cutoff_time_share"] == pytest.approx(1163986 / 4435209)
    assert left["cutoff_output_share"] == pytest.approx(196608 / 584220)
    assert left["opening_share"] == pytest.approx(765377 / 17572768)
    assert left["sources"]["recording"]["positions"] == [1] and len(client.fetched) == 4
    assert [a["id"] for a in panel["actions"]] == ["reasoning", "finish", "steps", "knowledge", "verify", "experts"]
    assert all(a["code"].startswith("src/ases/") and a["verify"] and a["tech"] for a in panel["actions"])
    ratios = panel["ratios"]
    for name, val in {"total": 2.78, "uncached": 7.72, "requests": 2.90, "platform_s": 3.85,
                      "program_s": 4.29, "output": 10.29, "minus_total": 2.75, "minus_uncached": 7.13}.items():
        assert ratios[name] == pytest.approx(val, abs=.005)
    d["performance"]["title"] = '<script>alert("x")</script>'
    page = eval_report.render(d).decode()
    assert 'href="#actions-1"' in page and 'id="actions-1"' in page and "相差 6 个通过用例" in page
    assert "优先排查主控的输出预算" in page and "3.05%" in page
    assert all(s in page for s in ("2.78×", "7.72×", "3.85×", "error_max_turns", "79/79", "73/79", "1,163.986 秒"))
    assert not any(s in page for s in ("private-detail", "<script>", "private-model", "private-test"))
    buf = BytesIO()
    eval_archive.write_archive(buf, Mock(), {"id": "a", "rounds": [], "diagnosis": {**d, "status": "ready"}})
    with ZipFile(buf) as archive:
        assert archive.read("analysis.html").decode() == page
        document = archive.read("iteration.md").decode()
        assert archive.read("DSH-EVIDENCE.txt") == eval_share.brief(d)
        assert "private-" not in archive.read("DSH-EVIDENCE.txt").decode()
        assert "前一轮/当轮/后一轮" in archive.read("DSH-ANALYSIS.md").decode()
        assert "回退条件" in archive.read("DSH-RETURN.md").decode()
        assert all(part in document for part in ("核心竞争力", "工程 · 主控编排", "单变量方案", "复测基线",
                                                    "17572768", "2611360", "风险", "core/edit_recovery.py"))
        assert "private-" not in document and "下一轮优先复核什么" in page


def test_early_finish_evidence_reaches_report_and_handoff_without_claiming_a_grade():
    plan, arms, traces = pair()
    stats = traces["full"][1, "20"]
    stats["ases"].update(last_change_step=181, verified_test_step=190, early_finish_step=191, done_step=0)
    d = review(plan, arms, traces)
    row = d["performance"]["panels"][0]["rows"][0]
    fact = eval_iteration.finish_fact(row)
    assert "第 190 步通过" in fact and "第 191 步起只允许 done" in fact and "未记录到成功交卷" in fact
    assert fact in eval_report.render(d).decode() and fact in eval_iteration.handoff(d).decode()
    evidence = next(e for e in d["evidence"] if e["arm"] == 0)
    assert fact in evidence["facts"] and fact in evidence["step_detail"]
    assert evidence["passed"] and evidence["execution_failed"]
    action = next(a for a in d["performance"]["panels"][0]["actions"] if a["id"] == "finish")
    assert "第 191 步已开始只允许 done" in action["change"]
    assert not eval_iteration.finish_fact({"last_change_step": 181})
    assert "第 192 步完成交卷" in eval_iteration.finish_fact({**row, "done_step": 192})
    stale = dict(last_change_step=189, last_passed_test_step=188, verified_test_step=0, early_finish_step=0, done_step=199)
    assert "第 188 步本地测试通过，但第 189 步又有修改" in eval_iteration.finish_fact(stale)


def test_progress_includes_restored_turns_and_recognized_test_outcome_only():
    plan, arms, traces = pair()
    stats = traces["full"][1, "20"]["ases"]
    stats.update(focus_after=1, reasoning_relapses=0, after_focus_turns=22, after_focus_cutoffs=3,
                 archived_reads=6, archive_references=45, archive_rereads=2, last_test_step=186,
                 last_test_result="unsupported", turns_explore=88, turns_edit=32, turns_test=10,
                 turns_no_action=14, turns_other=56)
    d = review(plan, arms, traces)
    facts = next(e for e in d["evidence"] if e["arm"] == 0)["facts"]
    page, handoff = eval_report.render(d).decode(), eval_iteration.handoff(d).decode()
    for signal in ("探索 88 轮", "第 186 步", "不满足整套测试识别条件", "累计发送地址 45 次",
                   "2 次读取", "共观察 22 轮，其中 3 轮再次发生纯推理截断"):
        assert signal in page and signal in handoff and signal in "".join(facts)
        assert signal in eval_share.brief(d).decode()
    assert "保留首次触发作为实验组" not in handoff
    assert not eval_iteration.progress_facts({})
    assert not eval_iteration.progress_facts({"last_test_step": 2, "last_test_result": "sensitive-raw-log"})
    data = eval_trace.parse_records([{"type": "result", "ases": {
        "after_focus_cutoffs": -2, "turns_other": True, "last_test_result": "sensitive-raw-log"}}])
    assert not {"last_test_result", "after_focus_cutoffs", "turns_other"}.intersection(data["summary"]["ases"])


def test_no_inferred_cost_for_missing_peer_or_partial_stop():
    plan, arms, traces = pair()
    attempt = arms[0]["rounds"][0]["attempts"][0]
    attempt.update(agent_exit=124, meta={"failure": "timeout"})
    panel = review(plan, arms, traces)["performance"]["panels"][0]
    assert panel["ratios"] == {}
    arms[1]["rounds"][0]["attempts"][0]["historical"] = True
    panel = review(plan, arms, {})["performance"]["panels"][0]
    assert len(panel["rows"]) == 1 and panel["rows"][0]["total"] is None and not panel["actions"]
    assert "performance" not in eval_diagnosis.diagnose({**plan, "formal": True}, arms, traces, metrics={})


def test_share_rebuilds_anonymous_metrics_and_model_selections_without_free_text():
    d = review(*pair(), client=Platform())
    secret = "private-agent-sentinel 10.22.33.44 /internal/source.go Authorization: Bearer fixture"
    d.update(source="inferhub", model=secret, findings=[{"title": secret}], summary=secret, note=secret)
    d["performance"].update(title=secret, model=secret)
    panel = d["performance"]["panels"][0]
    panel.update(task=secret, rep=secret, notes=[secret], ratios={"platform_s": secret})
    row = panel["rows"][0]
    row.update(name=secret, eid=99182731234, aid=secret, last_test_result=secret, step_limit=secret,
               evidence=secret, tail=[secret], progress=[secret], subtype=secret,
               reasoning_samples=[{"step": 6, "at": [987, 654], "before": [secret, 1], "code": secret}])
    row.update(milestones={"edit": secret}, patch_status=secret, issue=secret,
               sources={"recording": {"rows": secret, "proposals": {"test": {"position": secret}}}})
    panel["actions"][0].update(change=secret, hypothesis=secret, experiment=secret, title=secret, code=secret,
                               focus=secret, review_rank=secret, next_step=secret)
    brief = eval_share.brief(d)
    assert len(brief) > 2048 and brief == eval_share.brief(d)
    body = brief.decode()
    assert "79/79" in body and "73/79" in body and "步数耗尽" in body
    assert "edit_recovery.py" in body and "EditRecovery.record" in body and body.count("建议试验") >= 2
    assert not any(s in body for s in ("private-", "99182731234", "10.22.33.44", "Authorization",
                                       "source.go", "src/ases", "Bearer", "http://", "https://", "{", "#"))
    payload = eval_share.archive(d)
    assert payload == eval_share.archive(d)
    with ZipFile(BytesIO(payload)) as archive:
        assert archive.testzip() is None
        assert archive.namelist() == ["report.md", "iteration.md", "metrics.json"]
        for name in archive.namelist():
            body = archive.read(name).decode()
            assert not any(s in body for s in ("private-", "99182731234", "10.22.33.44", "Authorization",
                                                "source.go", "src/ases", "Bearer", "http://", "https://"))
        case = json.loads(archive.read("metrics.json"))["cases"][0]
        assert case["case"] == "T1 / R1" and case["actions"][0]["model_selected"]
        assert case["rows"][0]["total"] == 17572768 and case["ratios"]["total"] == pytest.approx(2.78, abs=.01)
        assert case["rows"][0]["reasoning_samples"] == [{"step": 6, "at": [987, 654]}]
        assert "79/79" in archive.read("report.md").decode()
        assert "端侧模型匹配" in archive.read("iteration.md").decode()


def test_plain_brief_orders_roles_and_does_not_compare_conflicting_scores():
    d = review(*pair(), client=Platform())
    panels = d["performance"]["panels"]
    rows = panels[0]["rows"]
    rows[0].update(exit=0, failed=False, exhausted=False)
    rows.reverse()
    text = eval_share.brief(d).decode()
    assert text.index("ASES") < text.index("OpenCode")
    assert "程序耗时比 4.29×" in text and "不含缓存总量比 7.72×" in text
    assert "3,271.223 秒" in text and "3.16×" in text and "+2,272,912" in text
    assert "主控 200" in text and "调用 5 次" in text and "复测" in text
    assert "ReadHistory.cutoff" in text and "Blackboard.can_review" in text and "select_regions" in text
    assert text.count("建议试验") >= 4 and text.count("风险") >= 4
    assert text.count("反证检查") == text.count("建议试验")
    assert "降低 15%" in text and "需消除" in text
    rows[0]["grades_conflict"] = True
    text = eval_share.brief(d).decode()
    assert "暂不比较" in text and "×" not in text and "建议试验" not in text
    panels.append(panels[0])
    assert "样本 2" in eval_share.brief(d).decode()


def test_share_preserves_missing_information_and_rules_after_model_failure():
    plan, arms, traces = pair()
    arms[1]["rounds"][0]["attempts"][0]["historical"] = True
    d = review(plan, arms, traces)
    d["model_error"] = "private-endpoint"
    with ZipFile(BytesIO(eval_share.archive(d))) as z:
        payload = json.loads(z.read("metrics.json"))
        assert payload["source"] == "fallback" and payload["cases"][0]["ratios"] == {}
        assert "private-endpoint" not in z.read("report.md").decode()
        assert "使用本机规则" in z.read("report.md").decode()


def test_client_404_preserves_report_and_agent_gets_fixed_facts_with_technology(monkeypatch):
    def infer(path, payload):
        assert path in ("/v1/chat/completions", "/v1/messages") and payload["stream"]
        sent = payload["messages"][-1]["content"]
        assert "优化候选 reasoning" in sent and "2.78×" in sent and "7.72×" in sent
        assert "EditRecovery.record" in sent and "检查点 A" in sent and "反证检查" in sent
        assert "竞争解释" in (payload.get("system") or payload["messages"][0]["content"])
        assert "private-" not in sent
        raise eval_diagnosis._RouteError("HTTP 404")

    monkeypatch.setattr(eval_diagnosis, "_inferhub", infer)
    args = dict(inferhub=True, model="test", client=Platform())
    d = review(*pair(), **args)
    assert d["source"] == "rules" and "404" in d["note"] and d["performance"]["panels"][0]["actions"]
    ident = next(e["id"] for e in d["evidence"] if e["arm"] == 0)
    suggestion = {"optimization_id": "reasoning", "title": "生成", "hypothesis": "模型假设",
                  "countercheck": "检查是否增加了重复读取", "focus": "B", "next_step": "replay",
                  "suggestion": "固定补丁复测", "evidence_ids": [ident]}
    monkeypatch.setattr(eval_diagnosis, "_completion", lambda *a: ("chat", json.dumps({"findings": [suggestion]})))
    d = review(*pair(), **args)
    assert d["source"] == "inferhub"
    assert "单变量复测" in d["analysis_prompt"]
    text = eval_share.brief(d).decode()
    assert "第 1 项" in text and "回放核对" in text and "重新投递长原文是否伴随截断复发" in text
    assert "固定补丁复测" not in text and "模型假设" not in text
    assert d["performance"]["panels"][0]["actions"][0]["experiment"] == "固定补丁复测"
    assert d["performance"]["panels"][0]["rows"][0]["passed"]
    assert "检查是否增加了重复读取" in eval_iteration.handoff(d).decode()
    suggestion.update(optimization_id="invented", hypothesis="无关联建议")
    retry = review(*pair(), **args)
    assert "无关联建议" not in eval_iteration.handoff(retry).decode()


def test_grade_and_proxy_require_explicit_current_evidence():
    assert eval_profile_inputs.scores({"f2p": "8/9", "p2p_passed": 3, "p2p_total": 3}, 1, "2") == {
        "f2p": [8, 9], "p2p": [3, 3]}
    assert not eval_profile_inputs.scores({"attempt_id": 3, "f2p": "1/1"}, 1, "2")
    assert not eval_profile_inputs.scores({"FAIL_TO_PASS": ["only-an-expectation"]}, 1, "2")
    assert not eval_profile_inputs.scores({"f2p": {"success": 3, "failure": 1, "total": 3}}, 1, "2")
    assert not eval_profile_inputs.inspect_turns([{"request": {"x": 1}, "historical": True}], 1, "2")
    assert not eval_profile_inputs.inspect_turns({"attempt_id": 9, "turns": [{"request": {"x": 1}}]}, 1, "2")
    marks = eval_profile_inputs.tool_marks([{"kind": "tool", "tool": "Bash", "n": 10,
                                             "input": {"command": "git commit -m private"}}])
    assert marks == {"milestones": {"commit": 10}}


def test_conflicting_grade_does_not_overwrite_platform_or_make_ratios():
    class Inconsistent(Platform):
        def review_json(self, eid, record, *, aid, item):
            if record == "artifacts":
                return {"private-task": {"RESOLVED": False, "f2p": "73/79"}}
            else:
                return super().review_json(eid, record, aid=aid, item=item)

    diagnosis = review(*pair(), client=Inconsistent())
    panel = diagnosis["performance"]["panels"][0]
    left, right = panel["rows"]
    assert left["passed"] and left["verdict_conflict"] and not right["verdict_conflict"]
    assert left["scores"]["f2p"] == [73, 79]
    assert not panel["ratios"] and "与答题记录冲突" in eval_report.render(diagnosis).decode()
    assert not diagnosis["performance"]["iteration"]["proposals"]


def test_iteration_uses_documented_strengths_and_never_counts_repeats_as_three_tasks():
    plan, arms, traces = pair()
    plan["eval_set"] = "perf-acceptance"
    d = review(plan, arms, traces)
    report = d["performance"]
    brief = report["iteration"]
    assert "演示" in brief["scope"] and len(brief["coverage"]) == 9
    axes = {p["action"]["id"]: p["action"]["axis"] for p in brief["proposals"]}
    assert axes["experts"] == "2 按结构切分" and axes["verify"] == "6 可验证的合并"
    assert axes["reasoning"] == axes["finish"] == "工程 · 主控编排"
    assert axes["steps"] == axes["knowledge"] == "1 虚拟上下文地址空间"
    assert brief["coverage"][1]["questions"] == 1
    report["suite"] = "swe-bench-pro-21"
    base = report["panels"][0]
    report["panels"] = [dict(base, rep=i) for i in (1, 2, 3)]
    same = eval_iteration.summarize(report)
    assert all(p["count"] == 1 and p["stage"] != "复核主因" for p in same["proposals"])
    report["panels"] = [dict(base, task=f"task{i}") for i in (1, 2, 3)]
    distinct = eval_iteration.summarize(report)
    assert distinct["coverage"][1]["questions"] == 3
    assert any(p["stage"] == "复核主因" for p in distinct["proposals"])
    assert all(p["stage"] != "复核主因" for p in eval_iteration.summarize(
        {**report, "suite": "perf-acceptance"})["proposals"])


def test_iteration_distinguishes_stale_claims_from_conflicts_and_blocks_unmetered_runs():
    plan, arms, traces = pair()
    row = traces["full"][1, "20"]
    row.update(failed=False, stop_code=None)
    arms[0]["rounds"][0]["attempts"][0].update(agent_exit=0, resolved=False)
    telemetry = row["ases"]
    telemetry.update(expert_claims=8, retained_claims=3, stale_claims=1, conflicting_claims=0,
                     expansions=5, unused_expansions=2, focus_after=1, reasoning_relapses=2)
    telemetry["calls"]["consult"] = 2
    def actions():
        return {a["id"]: a for a in review(plan, arms, traces)["performance"]["panels"][0]["actions"]}
    candidates = actions()
    assert "state" not in candidates and "首次纯推理截断" in candidates["reasoning"]["observed"]
    assert candidates["navigation"]["axis"].startswith("3 ")
    assert candidates["handoff"]["axis"].startswith("4 ")
    assert candidates["consult"]["axis"].startswith("7 ")
    telemetry["conflicting_claims"] = 1
    assert actions()["state"]["axis"].startswith("5 ")
    telemetry["unmetered"] = 1
    assert list(actions()) == ["meter"]
    assert not review(plan, arms, traces)["performance"]["panels"][0]["ratios"]


def test_legacy_report_still_opens_without_iteration_data():
    d = review(*pair())
    d["performance"].pop("iteration")
    for a in d["performance"]["panels"][0]["actions"]:
        a.pop("risk")
        a.pop("axis")
    assert "3.85×" in eval_report.render(d).decode()


def test_recording_without_finish_reasons_does_not_claim_observed_finish():
    detail = eval_profile_inputs.inspect_turns([
        {"request": {"model": "private"}, "response": {"choices": [{}]}},
        {"choices": [{"finish_reason": "length", "message": {"content": "partial"}}]},
        {"finish_reason": "stop", "usage": {"total_tokens": 11}},
    ], 1, "2")
    assert detail == {"rows": 3, "requests": 1, "responses": 2, "metered": 1,
                      "cutoffs": 1, "reasoning_only": 0, "positions": []}


def test_oversized_optional_evidence_keeps_local_diagnosis():
    client = Platform()
    client.review_json = Mock(side_effect=ValueError("analysis input too large"))
    panel = review(*pair(), client=client)["performance"]["panels"][0]
    assert client.review_json.call_count == 6
    assert panel["actions"] and panel["ratios"]["requests"] == pytest.approx(212 / 73)
    assert all(not r["scores"] and "recording" not in r["sources"] for r in panel["rows"])


def test_last_action_uses_response_calls_and_counts_only_later_recognizable_requests():
    call = {"function": {"name": "Bash", "arguments": json.dumps({"command": "go test private-path"})}}
    request = {"request": {"model": "private"}}
    turns = [{**request, "response": {"choices": [{"message": {"tool_calls": [call]}}]}},
             {"unrecognized": True}, request, request]
    data = eval_profile_inputs.inspect_turns(turns, 1, "2")
    assert data["proposals"] == {"test": {"position": 1, "later_requests": 2}}
    facts = "".join(eval_profile_inputs.proposal_facts(data))
    assert "不能证明" in facts and "private" not in str(data) + facts
