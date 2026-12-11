from ases.eval_ablation import arm_totals, task_cells, versus


def test_stats_grade_no_patch_exclude_broken_use_dates_then_trace_and_handle_missing_resources():
    attempts = [
        {"id": 1, "task": {"short_id": "a"}, "status": "done", "resolved": 1, "started_at": 100, "finished_at": 102},
        {"id": 2, "short_id": "b", "status": "failed"},
        {"id": 3, "short_id": "b", "status": "done", "resolved": False},
        {"id": 4, "short_id": "c", "status": "aborted", "resolved": True},
        {"id": 5, "short_id": "d", "status": "error", "resolved": False},
        {"id": 6, "short_id": "e", "status": "running"},
    ]
    rounds = [{"rep": 1, "attempts": attempts, "run": {"tokens_total": 120, "tool_calls": 18}},
              {"rep": 2, "attempts": [{"id": 7, "status": "done", "resolved": False}], "run": {"tool_calls": 3}}]
    stats, uses, tasks = arm_totals(rounds, {(1, "1"): {"abilities": {"board": 1, "verify": 1}, "seconds": 99},
                                            (1, "2"): {"abilities": {"experts": 2, "board": 3}, "seconds": 4}})
    assert stats == {"runs": 7, "graded": 4, "passed": 1, "broken": 2, "pass_rate": .25,
                     "tokens_per_run": 20, "tool_calls_per_run": 3, "seconds_per_run": 3}
    assert uses["traced"] == 2 and uses["abilities"]["board"] == {"runs": 2, "calls": 4}
    assert uses["abilities"]["experts"] == {"runs": 1, "calls": 2}
    assert tasks["b"] == {"runs": 2, "graded": 2, "passed": 0} and tasks["c"]["graded"] == 0
    assert task_cells(["b", "unseen"], [tasks, {}])[:2] == [
        {"task": "b", "cells": [tasks["b"], {"runs": 0, "graded": 0, "passed": 0}]},
        {"task": "unseen", "cells": [{"runs": 0, "graded": 0, "passed": 0}] * 2}]


def test_versus_compares_per_task_rates_and_uses_two_sided_exact_sign_test():
    reference = {str(i): {"passed": 1, "graded": 3} for i in range(7)}
    arm = {str(i): {"passed": 1, "graded": 2} for i in range(6)}
    arm["6"] = {"passed": 2, "graded": 6}
    arm["missing"] = {"passed": 1, "graded": 1}
    reference["missing"] = {"passed": 0, "graded": 0}
    result = versus(reference, arm)
    assert result == {"tasks": 7, "better": 6, "worse": 0, "same": 1, "delta": 1 / 7,
                      "p_value": .03125, "verdict": "better"}
    assert versus(arm, reference)["verdict"] == "worse"
    arm["5"] = {"passed": 1, "graded": 4}
    assert versus(reference, arm)["verdict"] == "unclear"
    del arm["5"]
    assert versus(reference, arm)["verdict"] == "too_few"
    assert versus(reference, {}) == {"tasks": 0, "better": 0, "worse": 0, "same": 0,
                                     "delta": None, "p_value": 1.0, "verdict": "too_few"}
