"""Diagnostic accounting distinguishes attempts, unique tasks and actual interventions."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ases.bench.loop_audit import Hold, audit
from ases.bench.loop_exposure import exposure
from ases.bench.schema import RunResult, write_jsonl
from test_loop_audit import arms


def _records(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_repeated_runs_do_not_create_more_independent_tasks(tmp_path):
    pair = arms(tmp_path, n=2, reps=6)
    file = pair[1] / "results.jsonl"
    rows = _records(file)
    for row in rows:
        # Half the repetitions succeed on each task in this arm.
        row["success"] = row["run_id"].endswith(("r0", "r1", "r2"))
    write_jsonl(file, rows)
    result = audit(*pair)
    assert result["tasks"] == 2 and result["pairs"] == 12
    assert result["cells"] == {"both": 1, "neither": 0, "gain": 1, "loss": 0}
    assert result["success_delta"] == 0
    assert result["status"] == "pilot" and result["ci95"] is None


def test_two_arms_cannot_silently_resolve_auto_to_different_values(tmp_path):
    pair = arms(tmp_path, n=1, reps=1)
    for folder in pair[:2]:
        file = folder / "exp.json"
        settings = _records(file)
        settings[0]["techniques"]["sweep"] = "auto"
        write_jsonl(file, settings)
        file = folder / "results.jsonl"
        rows = _records(file)
        rows[0]["meta"]["techniques"]["sweep"] = "on" if folder == pair[0] else "off"
        write_jsonl(file, rows)
    with pytest.raises(Hold, match="effective_switch_drift"):
        audit(*pair)


@pytest.mark.parametrize("prior", [0.25, 0.875])
def test_historical_child_spend_counts_toward_arm_budget_but_not_latest_attempt(tmp_path, prior):
    pair = arms(tmp_path, n=1, reps=1)
    file = pair[1] / "ledger.jsonl"
    calls = _records(file)
    calls[0]["cost_usd"] = 0.25
    earlier = calls[1] | {"ts": 6, "cost_usd": prior}
    write_jsonl(file, [earlier, *calls])
    file = pair[1] / "results.jsonl"
    rows = _records(file)
    rows[0]["cost_usd"] = 0.25
    interrupted = rows[0] | {"success": False, "error": "infra: interrupted", "cost_usd": prior,
                             "n_calls": 1, "meta": rows[0]["meta"] | {"attempt_start": 5}}
    write_jsonl(file, [interrupted, *rows])
    if prior > 0.75:
        with pytest.raises(Hold, match="arm_over_budget"):
            audit(*pair)
    else:
        result = audit(*pair)
        assert result["retry_usd"] == {"base": 0, "candidate": prior}
        assert result["per_pair_delta"]["usd"] == 0.25
        assert result["per_pair_delta"]["calls"] == 0


@pytest.mark.parametrize("defect", ["offset", "estimated", "boolean", "missing"])
def test_per_call_cost_is_checked_before_summing(tmp_path, defect):
    pair = arms(tmp_path, n=1, reps=1)
    file = pair[1] / "ledger.jsonl"
    calls = _records(file)
    if defect == "offset":
        calls[0]["cost_usd"], calls[1]["cost_usd"] = -2, 2
    elif defect == "estimated":
        calls[0]["cost_estimated"] = True
    elif defect == "boolean":
        calls[0]["cost_usd"] = False
    else:
        calls[0].pop("cost_usd", None)
    write_jsonl(file, calls)
    with pytest.raises(Hold, match="invalid_cost"):
        audit(*pair)


def test_item_proof_requires_an_actual_review_call():
    plans = [
        {"no_target": 1}, {"not_called": 1}, {"invalid_proof": 1}, {"undecided": 1},
        {"accepted": 1}, {"refuted": 1},
    ]
    rows = {}
    for i, plan in enumerate(plans):
        stats = dict(pending=1, no_target=0, not_called=0, invalid_proof=0, undecided=0, accepted=0, refuted=0)
        rows[str(i)] = RunResult("t", "C", str(i), False, meta={"item_proof": stats | plan})
    result = exposure("merge", rows, rows)
    # An inconclusive call still exercised the mechanism. A missing target did not.
    assert result["active"] == 4


@pytest.mark.parametrize("error,success,valid", [
    ("step limit", False, True),
    ("step limit", True, False),
    ("8 consecutive unusable model replies. Last observation: unparseable", False, True),
    ("RuntimeError('unexpected failure during grading')", False, False),
    ("RuntimeError('unexpected failure during grading')", True, False),
])
def test_runner_crashes_are_not_model_failures(tmp_path, error, success, valid):
    pair = arms(tmp_path, n=1, reps=1)
    file = pair[1] / "results.jsonl"
    row = _records(file)[0] | {"success": success, "error": error}
    write_jsonl(file, [row])
    if valid:
        assert audit(*pair)["cells"]["loss"] == 1
    else:
        with pytest.raises(Hold, match="runtime_error"):
            audit(*pair)
