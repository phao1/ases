"""Company experiments pair individual repetitions and resample independent tasks."""

import json
from pathlib import Path

import pytest

from ases.abilities import ALL
from ases.eval_bundle import VERSION
from ases.eval_metrics import experiment_metrics, graded_result, matching_attempts


def _experiment(count=30, repeats=(1,)):
    plan = {"model": "myai/demo", "eval_set": "suite", "baseline_verified": True, "formal": True,
            "tasks": [f"task-{i}" for i in range(count)], "repeats": list(repeats),
            "arms": [{"key": "full", "window": 200_000, "abilities": list(ALL), "opencode": "scout"},
                     {"key": "native", "window": 1_000_000, "abilities": [], "opencode": "native"}],
            "comparisons": [{"key": "north", "name": "等效能力差", "left": 0, "right": 1}]}
    arms, traces = [], {}
    for index, arm in enumerate(plan["arms"]):
        key = arm["key"]
        traces[key] = {}
        rows = []
        for rep in repeats:
            attempts = []
            for i, task in enumerate(plan["tasks"]):
                passed = i % 3 != 0 and index == 0
                attempts.append({"id": i + 1, "task": {"short_id": task}, "status": "done", "resolved": passed,
                                 "tokens_total": 100 if index else 180, "duration_ms": 1000 if index else 5000})
                traces[key][rep, str(i + 1)] = {"ases": {**arm, "requested_window": arm["window"],
                    "max_delivered_tokens": 6000, "unmetered": 0, "opencode_status": "succeeded",
                    "opencode_steps": 2, "opencode_version": VERSION, "calls": {"opencode": 1, "main": 0 if index else 1}}}
            rows.append({"rep": rep, "run": {"model": plan["model"], "version_label": key},
                         "evaluation_id": index * 1000 + rep, "attempts": attempts})
        arms.append({"id": key, "version": key, "status": "done", "rounds": rows})
    return plan, arms, traces


def test_single_execution_verification_is_independent_of_score_and_requires_evidence():
    plan, arms, traces = _experiment(1)
    plan.update(key="quick", formal=False, opencode_version=VERSION, arms=plan["arms"][:1], comparisons=[])
    plan["arms"][0]["time_limit_s"] = 300
    trace = traces["full"][1, "1"]
    trace.update(failed=False, patch="nonempty")
    trace["ases"]["time_limit_s"] = 300
    attempt = arms[0]["rounds"][0]["attempts"][0]

    def check():
        return experiment_metrics(plan, arms[:1], traces)["check"]

    assert check()["verified"] and check()["passed"] is False
    attempt["resolved"] = True
    assert check()["verified"] and check()["passed"] is True
    for target, field, value in ((trace, "patch", "empty"), (trace, "patch", "missing"),
                                  (trace, "failed", True), (trace["ases"], "timed_out", True),
                                  (trace["ases"], "time_limit_s", None), (trace["ases"], "opencode_status", "failed"),
                                  (attempt, "simulated", True), (attempt, "status", "failed"),
                                  (attempt, "agent_exit", 1), (attempt, "historical", True)):
        saved = target.get(field)
        target[field] = value
        assert not check()["verified"], field
        target[field] = saved


def _north(*args):
    return experiment_metrics(*args)["comparisons"][0]


def test_smoke_preserves_passing_patch_after_step_limit_and_separates_usage_sources():
    plan, arms, traces = _experiment(1)
    plan.update(key="smoke", formal=False)
    for i, (key, total, cache, seconds) in enumerate((
            ("full", 2611360, 14961408, 5145), ("native", 338448, 5987072, 1336))):
        row = arms[i]["rounds"][0]
        row.update(evaluation_id=100048 + i)
        row["attempts"][0].update(status="done", resolved=i == 0, agent_exit=1 - i, error=None,
                                  tokens_total=0, duration_ms=seconds * 1000)
        row["run"].update(total_tokens=str(total))
        traces[key][1, "1"].update(failed=i == 0, input_tokens=total - 100, output_tokens=100,
                                   cached_tokens=cache - 64, cache_write_tokens=64)
    traces["full"][1, "1"].update(stop_code="step_limit", patch="nonempty")
    result = _north(plan, arms, traces)
    assert result["pairs"] == 1 and result["left_rate"] == 1 and result["right_rate"] == 0
    assert result["time_ratio"] == pytest.approx(5145 / 1336)
    single = result["single_task"]
    a, b = single["arms"]
    assert a["passed"] and a["execution_failed"] and a["graded_after_stop"] and a["step_limit"] and a["agent_exit"] == 1
    assert not b["passed"] and not b["execution_failed"]
    assert result["token_ratio"] == single["platform_token_ratio"] == pytest.approx(2611360 / 338448)
    assert single["trace_token_ratio"] == pytest.approx(17572768 / 6325520)
    assert single["uncached_token_ratio"] == single["platform_token_ratio"]
    assert "异常退出" in result["reason"] and "本次不比较" not in result["reason"]
    # Legacy snapshots may have no platform total on one or both sides.
    arms[1]["rounds"][0]["run"].pop("total_tokens")
    result = _north(plan, arms, traces)
    single = result["single_task"]
    assert single["platform_token_ratio"] is None and single["arms"][1]["platform_tokens"] is None
    assert single["uncached_token_ratio"] == pytest.approx(2611360 / 338448)
    assert result["token_ratio"] == single["trace_token_ratio"] == pytest.approx(17572768 / 6325520)
    traces["native"][1, "1"].pop("cached_tokens")
    assert _north(plan, arms, traces)["single_task"]["uncached_token_ratio"] is None
    arms[0]["rounds"][0]["attempts"][0]["meta"] = {"failure": "agent"}
    assert _north(plan, arms, traces)["pairs"] == 1
    arms[0]["rounds"][0]["runner_fault"] = "runner_fallback"
    assert not _north(plan, arms, traces)["pairs"]


@pytest.mark.parametrize("override", [
    {"status": "failed"}, {"status": "error"}, {"resolved": False}, {"agent_exit": 124},
    {"meta": {"failure": "timeout"}}, {"historical": True},
])
def test_smoke_does_not_restore_ungraded_or_interrupted_pairs(override):
    plan, arms, traces = _experiment(1)
    plan.update(key="smoke", formal=False)
    attempt = arms[0]["rounds"][0]["attempts"][0]
    attempt.update(resolved=True, agent_exit=1)
    attempt.update(override)
    traces["full"][1, "1"].update(failed=True, stop_code="step_limit")
    result = _north(plan, arms, traces)
    assert not result["pairs"] and result["time_ratio"] is result["token_ratio"] is None
    assert result["single_task"]["platform_token_ratio"] is None


def test_opening_costs_are_already_in_the_total_and_only_counts_are_exported():
    plan, arms, traces = _experiment(1)
    plan.update(key="smoke", formal=False)
    trace = traces["full"][1, "1"]
    trace.update(input_tokens=90, cached_tokens=60, total_input_tokens=150, output_tokens=50)
    trace["ases"].update(opening_regions=5, opening_replies=4, opening_evidence=3,
                         opening_peak=4, opening_ms=1300, opening_tokens=100, opening_calls=5,
                         opening_text="untrusted source")
    result = _north(plan, arms, traces)
    a, b = result["single_task"]["arms"]
    assert a["usage"]["opening"] == {"regions": 5, "replies": 4, "evidence": 3,
                                     "peak": 4, "ms": 1300, "tokens": 100, "calls": 5}
    assert a["trace_tokens"] == 200 and "opening" not in b["usage"]
    assert "untrusted source" not in json.dumps(result)


def test_single_task_uses_only_paired_attempt_intervals_and_comparable_usage():
    plan, arms, traces = _experiment(1)
    plan.update(key="smoke", formal=False)
    a, b = [arm["rounds"][0] for arm in arms]
    a["attempts"][0].update(started_at=100, finished_at=190, tokens_total=0, resolved=True)
    a["run"].update(tokens_total=200, tool_calls=12)
    trace = traces["full"][1, "1"]
    trace.update(total_input_tokens=150, output_tokens=50)
    trace["ases"]["calls"].update(expert=4, private_role=1)
    b["attempts"][0].update(started_at=110, finished_at=140, tool_calls=4)
    result = _north(plan, arms, traces)
    pair = result["single_task"]
    assert pair["arms"][0]["usage"] == {"input": 150, "output": 50, "peak": 6000,
                                        "calls": {"main": 1, "opencode": 1, "expert": 4}}
    assert pair["overlap_seconds"] == 30 and pair["span_seconds"] == 90
    assert [(r["passed"], r["tokens"], r["seconds"], r["tool_calls"]) for r in pair["arms"]] == [
        (True, 200, 90, 12), (False, 100, 30, 4)]
    assert result["token_ratio"] == 2 and result["time_ratio"] == 3
    b["attempts"][0].update(started_at=200, finished_at=240)
    a["run"]["tokens_total"] = 0
    for trace in traces.values():
        trace[1, "1"].update(input_tokens=25, cached_tokens=40, output_tokens=5)
    result = _north(plan, arms, traces)
    assert result["single_task"]["overlap_seconds"] == 0
    assert result["token_ratio"] == 1
    assert all(r["tokens"] == 70 and r["tokens_source"] == "trace" for r in result["single_task"]["arms"])
    b["attempts"][0].pop("started_at")
    assert _north(plan, arms, traces)["single_task"]["overlap_seconds"] is None
    a["runner_fault"] = "runner_fallback"
    result = _north(plan, arms, traces)
    assert not result["pairs"] and result["token_ratio"] is None
    assert result["single_task"]["arms"][0] is None and result["single_task"]["span_seconds"] is None


def test_missing_main_is_not_proof_of_zero_calls_and_simulated_logs_never_verify():
    plan, arms, traces = _experiment()
    native = traces["native"][1, "1"]["ases"]
    native["calls"].pop("main")
    assert _north(plan, arms, traces)["window_checked"] == 59
    native["calls"]["main"] = 0
    native["simulated"] = True
    assert _north(plan, arms, traces)["verdict"] == "simulated"


def test_quick_reports_exact_missing_or_mismatched_fields_without_sharing_unknown_data():
    plan, arms, traces = _experiment(1)
    plan.update(key="quick", formal=False, opencode_version=VERSION, arms=plan["arms"][:1], comparisons=[])
    plan["arms"][0]["time_limit_s"] = 300
    trace = traces["full"][1, "1"]
    trace.update(failed=False, patch="nonempty")
    trace["ases"].update(time_limit_s=300, opencode_version="unexpected", unmetered=2, rejected=1)
    trace["ases"]["calls"].pop("main")
    trace["ases"].pop("max_delivered_tokens")
    check = experiment_metrics(plan, arms[:1], traces)["check"]
    assert set(check["window_issues"]) == {"opencode_version", "max_delivered_tokens", "calls.main", "unmetered"}
    assert "unexpected" not in str(check) and not check["verified"]


def test_report_uses_portal_metric_titles_and_distinguishes_missing_measurements():
    result = experiment_metrics(*_experiment(repeats=(1, 2)))
    content = json.loads((Path(__file__).parents[1] / "docs/portal/content.json").read_text(encoding="utf-8"))
    assert [row["title"] for row in result["metrics"]] == [row["title"] for row in content["design"]["metrics"]]
    assert all(row["value"] is None and row["reason"] for row in result["metrics"][1:5])
    assert "Token" in result["metrics"][-1]["value"]
    row = result["comparisons"][0]
    assert row["verdict"] == "cost_unknown" and row["baseline_verified"]
    assert row["window_checked"] == row["window_expected"] == 120
    assert row["tasks"] == 30 and row["pairs"] == 60
    assert (row["wins"], row["losses"], row["ties"]) == (20, 0, 10)
    assert row["ci"] == _north(*_experiment())["ci"]
    assert row["ci"][0] > 0 and row["delta"] == row["left_rate"] == 2 / 3 and row["right_rate"] == 0
    assert row["cost_basis"] == "tokens" and row["cost_ratio"] == 1.8 and row["time_ratio"] == 5
    assert row["cost_tasks"] == row["time_tasks"] == 30
    assert row["paired"][2] == {"task": "task-1", "rep": 1,
                               "left": {"attempt": "2", "evaluation_id": 1, "status": "done", "passed": True},
                               "right": {"attempt": "2", "evaluation_id": 1001, "status": "done", "passed": False}}


def test_pairing_uses_only_matching_repetitions_and_weights_tasks_equally():
    plan, arms, traces = _experiment(3, (1, 2))
    a1, a2 = [row["attempts"] for row in arms[0]["rounds"]]
    b1, b2 = [row["attempts"] for row in arms[1]["rounds"]]
    a1[0].update(status="failed", resolved=None)
    b1[0]["resolved"] = True
    a2[0].update(status="error", resolved=True)
    a1[2]["status"] = "aborted"
    b2[2]["status"] = "error"
    a2[1]["resolved"] = False
    row = _north(plan, arms, traces)
    assert row["verdict"] == "incomplete" and row["ci"] is None
    assert row["tasks"] == 2 and row["pairs"] == 3 and row["expected_pairs"] == 6
    assert row["win_tasks"] == ["task-1"] and row["loss_tasks"] == ["task-0"]
    assert row["left_rate"] == .25 and row["right_rate"] == .5 and row["delta"] == -.25
    assert graded_result({"status": "judging", "resolved": False}) is None


def test_ambiguous_or_different_experiments_are_never_paired():
    plan, arms, traces = _experiment(3, (1, 2, 3, 4, 5))
    first, second, third, fourth, fifth = arms[0]["rounds"]
    attempts = first["attempts"]
    attempts.extend([dict(attempts[0]), dict(attempts[1], historical=True), {"short_id": "extra", "resolved": True}])
    second["run"]["model"] = "other"
    third["run"]["version_label"] = "other"
    fourth["run"]["eval_set"] = "other"
    fifth["evaluation_id"] = arms[1]["rounds"][4]["evaluation_id"]
    assert ("task-0", 1) not in matching_attempts(plan, arms[0])
    row = _north(plan, arms, traces)
    assert row["verdict"] == "incomplete"
    assert [(pair["task"], pair["rep"]) for pair in row["paired"]] == [("task-1", 1), ("task-2", 1)]


@pytest.mark.parametrize("override", [{"window": 100_000}, {"requested_window": 100_000},
                                      {"max_delivered_tokens": 200_001}, {"unmetered": 1}, {"abilities": []},
                                      {"opencode": "native"}, {"opencode_status": "failed"},
                                      {"calls": {}}, {"calls": {"opencode": 1, "main": 0}},
                                      {"opencode_steps": 0}, {"opencode_version": "other"}])
def test_actual_trace_must_prove_mode_window_and_metering(override):
    plan, arms, traces = _experiment()
    traces["full"][1, "1"]["ases"].update(override)
    row = _north(plan, arms, traces)
    assert row["window_checked"] == 59 and row["verdict"] == "unverified"


def test_small_unverified_or_degenerate_groups_cannot_claim_equivalence():
    plan, arms, traces = _experiment(5, (1, 2, 3, 4, 5, 6))
    pilot = _north(plan, arms, traces)
    assert pilot["ci"] is None and pilot["verdict"] == "pilot"
    plan, arms, traces = _experiment()
    plan["baseline_verified"] = False
    assert _north(plan, arms, traces)["verdict"] == "unverified"
    plan["baseline_verified"] = True
    plan["capacity"] = 900_000
    assert _north(plan, arms, traces)["verdict"] == "unverified"
    plan["capacity"] = 1_000_000
    arms[0]["status"] = "aborted"
    assert _north(plan, arms, traces)["verdict"] == "incomplete"
    arms[0]["status"] = "done"
    for item in arms[0]["rounds"][0]["attempts"]:
        item["resolved"] = False
    tie = _north(plan, arms, traces)
    assert tie["delta"] == 0 and tie["ci"] is None and tie["verdict"] == "unclear"
    arms[0]["status"] = "running"
    assert _north(plan, arms, traces)["verdict"] == "pending"


def test_demo_retains_matched_scores_without_a_primary_conclusion():
    plan, arms, traces = _experiment()
    plan["eval_set"] = "perf-acceptance"
    result = experiment_metrics(plan, arms, traces)
    assert result["comparisons"][0]["delta"] > 0
    assert result["comparisons"][0]["verdict"] == "pilot"
    assert result["metrics"][0]["value"] is None and "不作主结论" in result["metrics"][0]["reason"]


def test_real_costs_and_genuine_runs_are_required_for_a_positive_conclusion():
    plan, arms, traces = _experiment()
    for i, arm in enumerate(arms):
        for attempt in arm["rounds"][0]["attempts"]:
            attempt["cost_usd"] = 2 if not i else 1
    assert _north(plan, arms, traces)["verdict"] == "superior"
    arms[0]["rounds"][0]["run"]["simulated"] = True
    assert _north(plan, arms, traces)["verdict"] == "simulated"


def test_costs_are_median_of_matched_task_ratios_and_never_inferred_from_run_totals():
    plan, arms, traces = _experiment(repeats=(1, 2))
    for index, arm in enumerate(arms):
        for row in arm["rounds"]:
            for i, item in enumerate(row["attempts"]):
                item["cost_usd"] = 1 if index else (100 if i == 0 else row["rep"] * 3)
    row = _north(plan, arms, traces)
    assert row["cost_ratio"] == 4.5 and row["cost_basis"] == "usd" and row["verdict"] == "over_budget"
    item = arms[0]["rounds"][0]["attempts"][1]
    item.pop("cost_usd")
    item.pop("tokens_total")
    arms[0]["rounds"][0]["run"]["tokens_total"] = 1_000_000
    missing = _north(plan, arms, traces)
    assert missing["cost_tasks"] == missing["token_tasks"] == 29 and missing["verdict"] == "incomplete"
    for key, cache in [("full", 3), ("native", 0)]:
        traces[key][1, "2"].update(input_tokens=5, output_tokens=3, cached_tokens=cache, cache_write_tokens=2)
    assert _north(plan, arms, traces)["cost_tasks"] == 30


def test_ablation_without_opencode_baseline_does_not_fill_north_star():
    plan, arms, traces = _experiment(2)
    plan["comparisons"][0].update(key="experts", ability="experts")
    traces["full"][1, "1"]["abilities"] = {"experts": 3}
    traces["full"][1, "2"]["abilities"] = {}
    result = experiment_metrics(plan, arms, traces)
    assert result["metrics"][0]["value"] is None
    row = result["comparisons"][0]
    assert row["verdict"] == "exploratory" and row["traced_pairs"] == 2 and row["activated_pairs"] == 1
    traces["full"][1, "1"]["abilities"] = {}
    assert "没有观察到" in _north(plan, arms, traces)["reason"]


def test_repeated_round_must_match_and_development_counters_are_numeric_only():
    plan, arms, traces = _experiment(2, (1, 2))
    plan["formal"] = False
    arms[1]["rounds"][1]["run"]["repeat_index"] = 1
    traces["full"][1, "1"]["ases"].update(expert_claims=4, retained_claims=3, private="never share")
    rows = _north(plan, arms, traces)["paired"]
    assert len(rows) == 2 and all(pair["rep"] == 1 for pair in rows)
    values = rows[0]["left"]["diagnostics"]
    assert values["expert_claims"] == 4 and values["retained_claims"] == 3 and "private" not in values
    plan["formal"] = True
    assert "diagnostics" not in _north(plan, arms, traces)["paired"][0]["left"]


def test_process_indicators_are_matched_counts_and_not_answer_level_rates():
    plan, arms, traces = _experiment(3)
    traces["full"][1, "1"]["ases"].update(expert_claims=4, retained_claims=3, board_claims=7, reviewed_claims=1)
    traces["full"][1, "2"]["ases"].update(expert_claims=0, retained_claims=0, board_claims=0, reviewed_claims=0)
    traces["full"][1, "3"]["ases"].update(expert_claims=10, retained_claims=3)
    arms[1]["rounds"][0]["attempts"][2]["status"] = "error"
    result = experiment_metrics(plan, arms, traces)
    row = result["comparisons"][0]
    assert row["left_diagnostics"]["handoff"] == {"numerator": 3, "denominator": 4, "attempts": 2, "rate": .75}
    assert row["left_diagnostics"]["evidence"]["rate"] == 1 / 7
    assert row["right_diagnostics"]["handoff"]["rate"] is None
    assert result["metrics"][3]["value"] is None and "3/4" in result["metrics"][3]["reason"]
    assert result["metrics"][4]["value"] is None and "1/7" in result["metrics"][4]["reason"]


def test_source_metrics_pool_only_matched_observations_and_preserve_missing():
    plan, arms, traces = _experiment(3)
    plan["formal"] = False
    for i in range(1, 4):
        traces["full"][1, str(i)]["ases"].update(
            expansions=i, max_depth=i, unused_expansions=1, location_cost=i,
            retrievals=i, retrieval_hits=1, repeat_retrievals=i-1, wasted_tokens=3, retrieval_tokens=10 * i,
            source_steps=[{"address": "private"}])
    arms[1]["rounds"][0]["attempts"][2]["status"] = "error"
    row = _north(plan, arms, traces)
    assert "private" not in json.dumps(row)
    stats = row["left_diagnostics"]["source_metrics"]
    assert stats["retrieval_hit_rate"] == stats["unused_expansion_rate"] == 2 / 3
    assert stats["location_cost"] == 1.5 and stats["max_depth"] == 2
    assert stats["wasted_token_share"] == .2 and stats["repeat_retrievals"] == 1
    assert row["right_diagnostics"]["source_metrics"]["retrievals"] is None
    assert row["paired"][0]["left"]["diagnostics"]["retrieval_hits"] == 1
