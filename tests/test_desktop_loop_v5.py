"""Exercise the v5 scheduler offline. Paid subprocesses are replaced at the boundary."""

from concurrent.futures import ThreadPoolExecutor
import json
from threading import Barrier

import pytest

from scripts import desktop_loop_v5 as cli, desktop_v5_board as board, desktop_v5_screen as screen
from scripts import desktop_v5_develop as dev
from scripts.desktop_v5_trees import DIRECTIONS

A, B = DIRECTIONS[:2]
REAL_EXECUTE = screen.execute


def invoke(args):
    return cli.command(args.split())


def selection(name, config=True):
    plan = dict(direction=name, suite="development", variable="test", tasks="a" * 64, ids=list("abcd"),
                arms=["control", "trial", "extra"] if name in (B, DIRECTIONS[6]) else ["control", "trial"])
    if config:
        plan["configuration"] = "d" * 64
    return plan


@pytest.fixture
def ready(monkeypatch, tmp_path):
    store = tmp_path / "runs/desktop-loop"
    monkeypatch.setattr(board, "ROOT", tmp_path / "control")
    old = store / "v4/board.json"
    old.parent.mkdir(parents=True)
    old.write_bytes(b"existing")
    monkeypatch.setattr(board, "STORE", store / "v5")
    root = tmp_path / "trees"
    monkeypatch.setattr(board, "prepare", lambda *_: {d: f"{i:040x}" for i, d in enumerate(DIRECTIONS, 1)})
    monkeypatch.setattr(board, "prepare_auditor", lambda repo, root, sha: sha)
    monkeypatch.setattr(screen, "check", lambda *_: None)
    monkeypatch.setattr(screen, "registered", lambda root, name, sha, audit, profile: selection(name, bool(profile)))
    monkeypatch.setattr(screen, "execute", lambda *_, **kw: pytest.fail("unexpected execution"))
    board.initialize(root, 8)
    yield root
    assert old.read_bytes() == b"existing"


def authorize():
    invoke("authorize --answers 16 --per-arm 0.1 --max-usd 1.6 --profile local --parallel 2")
    assert set(invoke("check").values()) == {"OK"}


def test_one_question_plan_nonprefix_and_authorization(ready):
    assert invoke("plan")["answers"] == 16
    assert invoke("plan --lanes 01 --ids c")["jobs"][A]["ids"] == ["c"]
    assert invoke("plan --lanes 01 --ids x")["jobs"][A]["state"] == "SKIPPED"
    with pytest.raises(ValueError, match="screen_lanes_only"):
        invoke("plan --lanes 08")
    with pytest.raises(ValueError, match="authorize_first"):
        invoke("run --cycle 1")
    authorize()
    with pytest.raises(ValueError, match="screen_cap"):
        invoke("run --cycle 1 --limit 2")
    assert not invoke("status")["cycles"]
    with pytest.raises(ValueError, match="frozen"):
        invoke("authorize --answers 20 --per-arm 1 --max-usd 40 --profile local")


def test_reserved_before_parallel_execution_and_idempotence(ready, monkeypatch):
    authorize()
    both = Barrier(2)
    calls = []

    def execute(root, job, auth, auditor, *, audit_only):
        calls.append(job["direction"])
        assert not audit_only
        both.wait(timeout=10)
        snap = invoke("status")
        assert snap["limits"]["remaining_answers"] == 11
        assert snap["cycles"]["1"][job["direction"]] == "RUNNING"
        with pytest.raises(ValueError, match="evaluation_pending"):
            invoke("develop --lane 01" if job["direction"] == A else "develop --lane 02")
        return {"failed_ids": ["a"]}

    monkeypatch.setattr(screen, "execute", execute)
    args = "run --lanes 01,02 --cycle 1"
    result = invoke(args)
    assert result["reserve_usd"] == "0.5"
    assert all(j["state"] == "AUDITED" for j in result["jobs"].values())
    assert invoke(args) == result and sorted(calls) == [A, B]
    with pytest.raises(ValueError, match="cycle_conflict"):
        invoke(args + " --limit 2")
    with pytest.raises(ValueError, match="already_initialized"):
        board.initialize(ready, 9)
    assert board.initialize(ready, 8)["limits"]["remaining_usd"] == "1.1"


def test_only_verified_wrong_cases_and_passing_guard(ready, monkeypatch):
    authorize()
    monkeypatch.setattr(screen, "execute", lambda root, j, *a, **kw: {"failed_ids": ["b", "d"] if
                        j["direction"] == A else []})
    invoke("run --cycle 1 --lanes 01,02 --limit 3")
    # A valid audit cannot name a case outside the actual selection.
    with pytest.raises(ValueError, match="invalid_history"):
        screen.select(selection(A), None, None, invoke("status --cycle 1")["jobs"][A], False)
    assert invoke("plan --lanes 02 --failed-from 1")["jobs"][B]["state"] == "NO_FAILURES"
    prior = dict(invoke("status --cycle 1")["jobs"][A], ids=list("abcd"))
    assert screen.select(selection(A), 1, None, prior, True) == ["a", "b"]
    assert screen.select(selection(A), None, None, prior, False) == ["b", "d"]
    with pytest.raises(ValueError, match="history_drift"):
        screen.select(selection(A), 1, None, dict(prior, configuration="other"), False)


def test_uncertain_round_reconcile_never_calls_model_or_changes_other_lane(ready, monkeypatch):
    authorize()
    attempts = []

    def execute(root, j, *a, audit_only):
        attempts.append((j["direction"], audit_only))
        if j["direction"] == B:
            raise OSError("raw output should not be retained")
        return {"failed_ids": ["b"]}

    monkeypatch.setattr(screen, "execute", execute)
    args = "run --cycle 1 --lanes 01,02 --limit 2"
    result = invoke(args)
    assert "raw output" not in json.dumps(result)
    assert result["jobs"][A]["state"] == "AUDITED"
    assert result["jobs"][B]["state"] == "UNCERTAIN"
    assert invoke(args) == result
    assert list(invoke("plan --failed-from 1")["jobs"]) == [A]
    plan = invoke("plan --lanes 01,02 --failed-from 1 --guard")
    assert plan["jobs"][A]["ids"] == ["a", "b"] and plan["jobs"][B]["state"] == "SKIPPED"
    held = invoke("reconcile --lane 02 --cycle 1 --idle")
    assert held["jobs"][B]["state"] == "HELD"
    assert invoke("status")["limits"]["remaining_answers"] == 6
    assert sorted(attempts) == [(A, False), (B, False), (B, True)]
    assert invoke("plan --lanes 02 --failed-from 1")["jobs"][B]["reason"] == "no_audited_source"
    with pytest.raises(ValueError, match="not_recoverable"):
        invoke("reconcile --lane 02 --cycle 1 --idle")


def test_gain_must_link_to_same_question_and_loss_is_retained():
    report = {"review": [{"ordinal": 2, "base": 0, "candidate": 1}], "active_ids": ["a"], "cells": {"loss": 0}}
    assert screen.classify(["a", "b"], report)["signal"] == "INCONCLUSIVE"
    report["active_ids"] = ["b"]
    assert screen.classify(["a", "b"], report)["linked_gain_ordinals"] == [2]
    report["cells"]["loss"] = 1
    assert screen.classify(["a", "b"], report)["signal"] == "REGRESSION"


def test_eight_outstanding_tickets_and_frozen_auditor(ready, monkeypatch):
    authorize()
    monkeypatch.setattr(dev, "_check", lambda *_: None)
    with ThreadPoolExecutor(max_workers=8) as pool:
        tickets = list(pool.map(lambda d: invoke(f"develop --lane {d[:2]}"), DIRECTIONS))
    assert len({t["nonce"] for t in tickets}) == 8
    assert invoke("develop --lane 01") == tickets[0]
    assert invoke("status")["remaining_changes"] == 0
    assert invoke("plan --lanes 01")["jobs"][A]["reason"] == "development_pending"
    frozen = invoke("status")["auditor"]
    new = "f" * 40
    monkeypatch.setattr(dev, "receive", lambda *args: new)
    t = tickets[-1]
    receipt = dict(nonce=t["nonce"], base=t["base"], state="READY_FOR_RETEST", commit=new)
    with board.transaction() as state:
        assert board.record(state, DIRECTIONS[-1], receipt) == receipt
        assert board.record(state, DIRECTIONS[-1], receipt) == receipt
        assert state["heads"][DIRECTIONS[-1]] == new and state["auditor"] == frozen
        assert "audit" in state["checked"] and DIRECTIONS[-1] not in state["checked"]
    with pytest.raises(ValueError, match="change_cap"):
        invoke("develop --lane 08")


def test_interruption_after_dispatch_requires_audit_without_resubmission(ready, monkeypatch):
    authorize()
    attempts = []

    def interrupted(root, j, *a, audit_only):
        attempts.append(audit_only)
        if not audit_only:
            raise KeyboardInterrupt
        return {"failed_ids": ["a"]}

    monkeypatch.setattr(screen, "execute", interrupted)
    args = "run --cycle 1 --lanes 01"
    with pytest.raises(KeyboardInterrupt):
        invoke(args)
    with pytest.raises(ValueError, match="reconcile_running"):
        invoke(args)
    with pytest.raises(ValueError, match="reconcile_running"):
        invoke("run --cycle 2 --lanes 02")
    started = invoke("status --cycle 1")["jobs"][A]
    assert started["state"] == "RUNNING" and started["elapsed_seconds"] >= 0
    assert started["result_files"] == {"control": None, "trial": None}
    verified = invoke("reconcile --cycle 1 --lane 01 --idle")
    assert verified["jobs"][A]["state"] == "AUDITED"
    assert invoke(args) == verified and attempts == [False, True]
    assert invoke("status")["limits"]["remaining_answers"] == 14


def test_paid_run_and_read_only_audit_are_bound_to_original_revision(ready, monkeypatch):
    authorize()
    calls = []

    def worker(tree, op, **req):
        calls.append((tree, op))
        if op == "run":
            assert req["cycle"] in (1, 2) and req["ids"] == ["b"]
            return {"ok": True}
        assert tree == ready / ".audit" / screen.AUDITOR
        assert req["folder"].endswith("round-1")
        arm = dict(active_ids=["b"], review=[dict(ordinal=1, base=0, candidate=1)], cells={"loss": 0})
        return dict(direction=A, baseline="control", comparisons={"trial": arm}, failed_ids=["b"])

    frozen = invoke("status")["auditor"]
    monkeypatch.setattr(screen, "execute", REAL_EXECUTE)
    base = invoke("status")["heads"][A]
    monkeypatch.setattr(screen, "revision", lambda root, name: frozen if name == screen.AUDITOR else base)
    monkeypatch.setattr(screen, "worker", worker)
    item = invoke("run --cycle 1 --lanes 01 --ids b")
    assert item["jobs"][A]["result"]["comparisons"]["trial"]["signal"] == "SIGNAL"
    assert [op for _, op in calls] == ["run", "audit"]
    monkeypatch.setattr(screen, "revision", lambda root, name: "a" * 40 if name == screen.AUDITOR else base)
    item = invoke("run --cycle 2 --lanes 01 --failed-from 1")
    assert item["jobs"][A]["reason"] == "auditor_drift"
    assert [op for _, op in calls] == ["run", "audit", "run"]
