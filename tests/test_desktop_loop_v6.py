"""Hermetic V6 state machine tests. No profile, gateway, Docker, Git transport or API."""
from __future__ import annotations

from hashlib import sha256
import json

import pytest

from scripts import desktop_v6_control as ctl
from scripts.desktop_loop_v6 import command
from scripts.desktop_v6_report import ARMS, STAGES, decide


def _result(team=True, guard=False):
    metrics = dict(success=team or guard, calls=5, expert_calls=2 if team else 0, noncached_tokens=13, tokens=45,
                   seconds=2 if team else 1, usd=.01, window=200000, step_limit=False)
    f = dict(truth_items=5, expert_calls=metrics["expert_calls"], expert_visible=4, proposed=3, grounded=3,
             novel=3, delivered=2, rechecked=2, adopted=2, linked=1, adopted_regions=2, visible=5,
             main_source_estimate=50000, unique_source_estimate=300000 if team else 50000,
             final_hits=5 if team else 4, false_positives=0)
    return dict(metrics=metrics, funnel=f)


@pytest.fixture
def pilot(tmp_path, monkeypatch):
    store = tmp_path / "store"
    monkeypatch.setattr(ctl, "ROOT", tmp_path / "control")
    monkeypatch.setattr(ctl, "STORE", store)
    state = dict(sent=[], profiles=0, decisions={}, fail=False, identity=dict(digest="fixture", max_calls=60,
                                                                           task_usd=.15))
    monkeypatch.setattr(ctl, "_clean", lambda p: None)
    monkeypatch.setattr(ctl.trees, "_identity", lambda p: (tmp_path / "git", ctl.BASE, "HEAD"))
    monkeypatch.setattr(ctl.trees, "_git", lambda p, *a, **kw: ctl.BASE)
    monkeypatch.setattr(ctl.trees, "prepare", lambda *a: dict.fromkeys(ctl.trees.DIRECTIONS, ctl.BASE))
    monkeypatch.setattr(ctl.trees, "prepare_auditor", lambda *a: ctl.BASE)

    def child(current, op, stage="", **kw):
        folder = store / stage
        if op == "select":
            folder.mkdir(exist_ok=True)
            tasks = folder / "tasks.jsonl"
            tasks.write_bytes(stage.encode())
            return dict(stage=stage, seed=2 if stage == "replicate" else 1, task_id=stage,
                        tasks_sha256=sha256(tasks.read_bytes()).hexdigest(), regions=9, primary_estimate=150,
                        evidence_regions=1 if stage == "guard" else 5, evidence_items=5)
        if op == "profile":
            state["profiles"] += 1
            return state["identity"].copy()
        group = kw["group"]
        if op == "dispatch":
            # Check reservation and dispatch are durable even if the parent dies now.
            snapshot = ctl.load()
            assert snapshot["active"] == [stage, group] == snapshot["dispatched"][-1]
            assert snapshot["reserved"] >= len(state["sent"]) + 1
            state["sent"].append((stage, group))
            arm = folder / group
            (arm / "handoffs").mkdir(parents=True)
            (arm / "ledger.jsonl.attempts").mkdir()
            marker = sha256(f"{group}-{stage}-r0".encode()).hexdigest()
            (arm / "ledger.jsonl.attempts" / marker).write_bytes(b"0")
            for f in ("exp.json", "results.jsonl", "ledger.jsonl", "delivery.json", f"handoffs/{group}-{stage}-r0.jsonl"):
                (arm / f).write_bytes(b"{}\n")
            if state["fail"]:
                raise RuntimeError("interrupted")
            return {}
        assert op == "audit"
        return state["decisions"].get((stage, group), _result(group == "C", stage == "guard"))

    monkeypatch.setattr(ctl, "worker", child)
    assert len(command(["prepare", "--root", str(tmp_path / "v6")])["heads"]) == 8
    assert command(["plan"])["state"] == "PLANNED"
    return state


def _authorize(answers=6, usd="0.60", profile="sample"):
    return command(["authorize", "--answers", str(answers), "--per-arm", ".1", "--usd", usd, "--profile", profile])


def test_default_offline_preselection_has_no_budget_or_ticket(pilot):
    data = command(["status"])
    assert not pilot["profiles"] and not pilot["sent"] and data["limits"] is None
    assert len(data["plans"]) == 3 and data["changes_left"] == 0
    with pytest.raises(ValueError, match="change_cap"):
        command(["develop", "--lane", "04"])
    with pytest.raises(ValueError, match="not_authorized"):
        command(["run"])


def test_auto_screen_stops_after_two_answers_without_fresh_item(pilot):
    _authorize()
    win = _result()
    win["funnel"]["linked"] = 0
    pilot["decisions"]["probe", "C"] = win
    result = command(["run"])
    assert result["state"] == "UNLINKED_WIN" and result["reserved"] == 2
    assert pilot["sent"] == [("probe", "C1"), ("probe", "C")]
    with pytest.raises(ValueError, match="not_authorized"):
        command(["run"])
    assert len(pilot["sent"]) == 2


def test_allow_replication_then_stop_before_guard_on_null_result(pilot):
    _authorize()
    pilot["decisions"]["replicate", "C1"] = _result()
    result = command(["run"])
    assert result["state"] == "BOTH_PASS" and result["reserved"] == 4
    assert set(result["arms"]) == {"probe", "replicate"}


def test_allow_all_only_after_two_independent_linked_wins(pilot):
    _authorize()
    result = command(["run"])
    assert result["state"] == "SCREEN_SIGNAL"
    assert pilot["sent"] == [(s, a) for s in STAGES for a in ARMS]
    assert result["reserved"] == 6 and result["limits"]["reserved_usd"] == "0.6"
    assert result["decisions"]["probe"]["delta"]["pass"] == 1
    assert result["decisions"]["guard"]["delta"]["pass"] == 0
    assert result["decisions"]["probe"]["cross_window_coverage"]
    assert result["decisions"]["probe"]["expert_only_estimate"] == 250000
    assert "sample" not in json.dumps(result)
    assert "SCREEN_SIGNAL" in (ctl.STORE / "report.md").read_text("utf-8")


def test_guard_regression_survives_two_positive_pairs(pilot):
    _authorize()
    pilot["decisions"]["guard", "C"] = _result(False)
    assert command(["run"])["state"] == "REGRESSION"


@pytest.mark.parametrize("field,value", [("linked", 0), ("expert_calls", 0), ("adopted_regions", 1),
                                        ("false_positives", 1), ("final_hits", 4), ("rechecked", 0)])
def test_no_expansion_on_inadequate_evidence(field, value):
    result = _result()
    result["funnel"][field] = value
    assert decide("probe", dict(C1=_result(False), C=result))["verdict"] == "UNLINKED_WIN"


def test_step_limit_is_not_a_control_win():
    solo = _result(False)
    solo["metrics"]["step_limit"] = True
    assert decide("probe", dict(C1=solo, C=_result()))["verdict"] == "STEP_LIMIT"


@pytest.mark.parametrize("usd", ["0.59", "nan", "inf", "-1"])
def test_pair_must_fit_entire_reservation(pilot, usd):
    with pytest.raises(ValueError, match="invalid_limits"):
        _authorize(6, usd)
    assert not pilot["sent"]


def test_extension_cannot_change_model_or_repeat_arm(pilot):
    _authorize(2, ".2")
    assert command(["run"])["state"] == "NEEDS_BUDGET"
    with pytest.raises(ValueError, match="authorization_drift"):
        _authorize(profile="other")
    _authorize()
    assert command(["run"])["state"] == "SCREEN_SIGNAL"
    assert len(set(pilot["sent"])) == len(pilot["sent"]) == 6


def test_interrupted_arms_are_read_back_only(pilot):
    _authorize()
    pilot["fail"] = True
    with pytest.raises(RuntimeError):
        command(["run"])
    assert command(["status"])["active"] == ["probe", "C1"]
    with pytest.raises(ValueError, match="reconcile_required"):
        command(["run"])
    pilot["fail"] = False
    assert command(["reconcile", "--idle"])["active"] is None
    assert len(pilot["sent"]) == 1
    assert command(["run"])["state"] == "SCREEN_SIGNAL"
    assert len(pilot["sent"]) == len(set(pilot["sent"])) == 6


def test_missing_or_drifting_files_never_trigger_replay(pilot):
    _authorize()
    pilot["fail"] = True
    with pytest.raises(RuntimeError):
        command(["run"])
    (ctl.STORE / "probe" / "C1" / "delivery.json").unlink()
    with pytest.raises(OSError):
        command(["reconcile", "--idle"])
    assert len(pilot["sent"]) == 1 and command(["status"])["active"] == ["probe", "C1"]


@pytest.mark.parametrize("file,reason", [("C1/ledger.jsonl", "artifact_drift"), ("tasks.jsonl", "task_drift")])
def test_modified_first_pair_blocks_further_expansion(pilot, file, reason):
    _authorize(2)
    command(["run"])
    _authorize()
    (ctl.STORE / "probe" / file).write_bytes(b"changed")
    with pytest.raises(ValueError, match=reason):
        command(["run"])
    assert len(pilot["sent"]) == 2


def test_changed_profile_blocks_before_dispatch(pilot):
    _authorize()
    pilot["identity"]["max_calls"] = 100
    with pytest.raises(ValueError, match="settings_drift"):
        command(["run"])
    assert not pilot["sent"]


def test_coverage_and_collaboration_signals_are_separate():
    solo, team = _result(False), _result()
    team["funnel"]["unique_source_estimate"] = 190000
    result = decide("probe", dict(C1=solo, C=team))
    assert result["verdict"] == "EXPAND" and not result["linked_wider_coverage"]
    team["funnel"]["unique_source_estimate"] = 230000
    assert decide("probe", dict(C1=solo, C=team))["linked_wider_coverage"]
    solo["funnel"]["unique_source_estimate"] = 240000
    result = decide("probe", dict(C1=solo, C=team))
    assert result["cross_window_coverage"] and not result["linked_wider_coverage"]


def test_independent_development_receipts_cannot_change_the_frozen_pair(pilot, tmp_path, monkeypatch):
    from scripts import desktop_v5_develop

    # Simulate a fresh control workspace with a separate, explicit ticket cap.
    state = ctl.load()
    state["changes"] = 2
    ctl.save(state)
    monkeypatch.setattr(desktop_v5_develop, "_check", lambda *args: None)
    monkeypatch.setattr(desktop_v5_develop, "_scope", lambda *args: None)
    new = "1" * 40
    monkeypatch.setattr(ctl.trees, "_git", lambda *a, **kw: f"{new} {ctl.BASE}")
    a = command(["develop", "--lane", "04"])
    b = command(["develop", "--lane", "08"])
    assert a["nonce"] != b["nonce"] and b == command(["develop", "--lane", "08"])
    receipt = tmp_path / "receipt.json"
    receipt.write_text(json.dumps(dict(nonce=b["nonce"], base=b["base"], commit=new,
                                       state="READY_FOR_RETEST")), encoding="utf-8")
    with pytest.raises(ValueError, match="unknown_receipt"):
        command(["receive", "--lane", "04", "--receipt", str(receipt)])
    command(["receive", "--lane", "08", "--receipt", str(receipt)])
    updated = ctl.load()
    assert updated["heads"]["08-measurement"] == new and updated["heads"]["04-protocol"] == ctl.BASE
    assert updated["auditor"] == updated["base"] == ctl.BASE
    assert updated["plans"] == state["plans"] and not pilot["sent"]


def test_stale_expansion_decision_never_releases_another_pair(pilot):
    _authorize(2)
    command(["run"])
    _authorize()
    state = ctl.load()
    state["arms"]["probe"]["C"]["funnel"]["linked"] = 0
    ctl.save(state)
    with pytest.raises(ValueError, match="decision_drift"):
        command(["run"])
    assert len(pilot["sent"]) == 2


def test_profile_is_frozen_and_local_settings_are_not_returned(monkeypatch):
    from dataclasses import replace
    from ases.models import ModelProfile
    from scripts import desktop_v6_worker as worker

    profile = ModelProfile("sample", "https://local.invalid/v1", "test", 200000, free=True)
    monkeypatch.setattr(worker, "select_profile", lambda *args: profile)
    request = dict(op="profile", folder=".", auth=dict(profile="sample"))
    result = worker.execute(request)
    assert set(result) == {"digest", "max_calls", "task_usd"}
    assert "local.invalid" not in json.dumps(result)
    assert worker.fingerprint(replace(profile, model="other")) != result
    profile = replace(profile, free=False)
    with pytest.raises(ValueError, match="pricing_unknown"):
        worker.execute(request)
    profile = replace(profile, free=True, context_window=64000)
    with pytest.raises(ValueError, match="profile_unavailable_or_incompatible"):
        worker.execute(request)


@pytest.mark.parametrize("stage,group,count,credit", [
    ("probe", "C1", 1, 0), ("probe", "C", 2, 1), ("replicate", "C1", 3, 2), ("guard", "C", 6, 5)
])
def test_runtime_cutoff_ends_pilot_without_counting_or_replaying(pilot, stage, group, count, credit):
    _authorize()
    metrics = _result()["metrics"]
    metrics.update(success=None, failure=dict(code="reply_truncated", role="main", completed_steps=4,
                                            delivered_turns=4, requested_output_limit=1500, completion_tokens=1500))
    pilot["decisions"][stage, group] = {"metrics": metrics}
    result = command(["run"])
    assert result["state"] == "RUNTIME_ERROR" and result["active"] is None
    assert result["reserved"] == count + count % 2
    assert len(pilot["sent"]) == len(result["dispatched"]) == count
    assert sum(map(len, result["arms"].values())) == credit
    assert stage not in result["decisions"] and group not in result["arms"][stage]
    assert result["failure"]["group"] == group and result["failure"]["stage"] == stage
    assert command(["status"]) == result
    report = (ctl.STORE / "report.md").read_text("utf-8")
    assert "ReplyTruncated" in report and "不评分" in report
    for args in (["run"], ["reconcile", "--idle"]):
        with pytest.raises(ValueError):
            command(args)
    assert len(pilot["sent"]) == count


def test_uncertain_dispatch_reconciles_to_unscored_failure_once(pilot):
    _authorize()
    pilot["fail"] = True
    with pytest.raises(RuntimeError):
        command(["run"])
    pilot["decisions"]["probe", "C1"] = dict(metrics=dict(
        success=None, calls=1, tokens=500, seconds=1, usd=0,
        failure=dict(code="reply_truncated", role="main", completed_steps=0,
                     delivered_turns=0, requested_output_limit=None, completion_tokens=200)))
    result = command(["reconcile", "--idle"])
    assert result["state"] == "RUNTIME_ERROR" and result["reserved"] == 2
    assert result["arms"] == {"probe": {}} and result["decisions"] == {}
    assert pilot["sent"] == [("probe", "C1")]
