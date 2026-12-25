"""Offline replay of one coordinator driving independently identified experiments."""

from copy import deepcopy

import pytest

from scripts.desktop_parallel import advance, summary


BASE, HEAD = "a" * 40, "b" * 40
D1, D2 = "1" * 64, "2" * 64
A, B, C = "a" * 32, "b" * 32, "c" * 32


def rows(score=1):
    return [dict(id=f"T{i}", f2p=[score, 10], p2p=[6, 6], passed=False,
                 verified=True, paired=True, timeout=False, chain=i <= 2) for i in range(1, 6)]


def step(s, kind, **fields):
    event = dict(at=s["revision"] if s else 0, event=kind, **fields)
    before = deepcopy(s)
    try:
        return advance(s, event)
    finally:
        assert s == before


def start(previous=None, digests=(D1, D2), **overrides):
    fields = dict(rules=HEAD, head=HEAD, base=BASE, batches=6, commits=3, parallel=2,
                  authorized=True, idle=True, plans=[dict(plan=d, reference=rows()) for d in digests])
    return step(previous, "start", **{**fields, **overrides})


def develop(s):
    nonce = f"{s['revision']:032x}"
    commit = f"{s['revision']:040x}"
    wait = step(s, "develop", parent=s["head"], nonce=nonce, technique="T6", target="T6")
    receipt = dict(nonce=nonce, base=s["head"], state="READY_FOR_RETEST", commit=commit)
    return step(wait, "code", receipt=receipt, parents=[s["head"]], remote=commit, scope_verified=True)


def launch(s, slot, job, **overrides):
    fields = dict(slot=slot, job=job, head=s["head"], loaded=s["head"],
                  plan=s["plans"][slot - 1]["plan"], tested=True, exclusive=True)
    return step(s, "launch", **{**fields, **overrides})


def receipt(s, job, kind="received", **overrides):
    slot = next(slot for slot in s["slots"] if slot.get("job") == job)
    return step(s, kind, **{"job": job, "head": s["head"], "plan": slot["plan"], **overrides})


def report(s, job, **overrides):
    fields = dict(audited=True, comparable=True, evidence=True, rows=rows(2))
    return receipt(s, job, "report", **{**fields, **overrides})


def pair(**options):
    s = develop(start(**options))
    return receipt(receipt(launch(launch(s, 1, A), 2, B), B), A)


def advice(s, action):
    nonce = f"{s['revision']:032x}"
    w = step(s, "ask", parent=s["head"], nonce=nonce)
    return step(w, "advice", receipt=dict(nonce=nonce, base=s["head"], state="DIAGNOSED",
                                          action=action, commit=None))


def test_concurrency_window_refills_out_of_order_and_round_advances_only_once():
    s = pair(digests=(D1, D2, D1))
    assert summary(s)["active"] == [A, B]
    assert summary(s)["launchable"] == []
    with pytest.raises(ValueError, match="slot_unavailable"):
        launch(s, 3, C)
    s = report(s, B)
    assert summary(s)["launchable"] == [3] and s["phase"] == "TRACK"
    s = receipt(launch(s, 3, C), C)
    s = report(s, C, rows=rows(3))
    assert s["base"] == BASE and summary(s)["active"] == [A]
    assert all(p["reference"] == rows() for p in s["plans"])
    assert not any("rows" in slot for slot in summary(s)["slots"])
    with pytest.raises(ValueError):
        develop(s)
    with pytest.raises(ValueError):
        start(s)
    s = report(s, A)
    assert s["phase"] == "PLAN" and s["base"] == s["head"] == s["candidate"]
    assert [p["reference"] for p in s["plans"]] == [rows(2), rows(2), rows(3)]
    assert summary(s)["remaining"] == {"attempts": 30, "commits": 2, "batches": 3}
    next_round = develop(s)
    assert next_round["round"] == 2 and next_round["head"] != s["head"]
    assert summary(next_round)["launchable"] == [1, 2]
    with pytest.raises(ValueError, match="duplicate_job"):
        launch(next_round, 1, A)
    with pytest.raises(ValueError, match="preflight_failed"):
        launch(next_round, 1, "d" * 32, loaded=s["head"])


def test_reservation_is_a_real_slot_and_recovery_stays_with_the_original_id():
    s = launch(develop(start(digests=(D1, D1))), 1, A)
    assert summary(s)["active"] == [A] and summary(s)["launchable"] == [2]
    with pytest.raises(ValueError, match="unconfirmed_delivery"):
        report(s, A)
    for job in (A, s["nonce"]):
        with pytest.raises(ValueError, match="duplicate_job"):
            launch(s, 2, job)
    s = launch(s, 2, B)
    with pytest.raises(ValueError, match="stale_revision"):
        advance(s, dict(event="received", at=s["revision"] - 1, job=A, head=s["head"], plan=D1))
    with pytest.raises(ValueError, match="uncertain_delivery"):
        step(s, "undelivered", job=A, confirmed_unsent=False)
    s = step(s, "undelivered", job=A, confirmed_unsent=True)
    with pytest.raises(ValueError, match="uncertain_delivery"):
        step(s, "undelivered", job=A, confirmed_unsent=True)
    assert not s["slots"][1]["delivery_recovered"]
    s = receipt(s, A)
    with pytest.raises(ValueError, match="already_received"):
        receipt(s, A)
    with pytest.raises(ValueError, match="uncertain_delivery"):
        step(s, "undelivered", job=A, confirmed_unsent=True)
    assert summary(s)["remaining"]["attempts"] == 40


def test_reports_and_readback_are_bound_to_one_job_plan_and_candidate():
    s = pair()
    for invalid in (dict(plan=D2), dict(head=BASE), dict(audited=False), dict(rows=rows()[:4])):
        with pytest.raises(ValueError):
            report(s, A, **invalid)
    s = receipt(s, A, "readback", missing=True)
    with pytest.raises(ValueError, match="readback_denied"):
        receipt(s, A, "readback", missing=True)
    s = receipt(s, B, "readback", missing=True)
    s = report(s, B)
    with pytest.raises(ValueError, match="wrong_job"):
        report(s, B)
    assert summary(s)["active"] == [A]
    assert summary(s)["remaining"]["attempts"] == 40


@pytest.mark.parametrize("problem", ["regression", "external", "inconclusive"])
def test_one_good_result_cannot_mask_a_failed_or_unverified_peer(problem):
    s = pair()
    if problem == "external":
        with pytest.raises(ValueError, match="not_terminal"):
            receipt(s, A, "fault", cause="external", terminal=False)
        s = receipt(s, A, "fault", cause="external", terminal=True)
    elif problem == "regression":
        regressed = rows(3)
        regressed[2]["p2p"][0] -= 1
        s = report(s, A, rows=regressed)
    else:
        s = report(s, A, comparable=False)
    assert s["phase"] == "TRACK" and summary(s)["active"] == [B]
    s = report(s, B)
    assert s["base"] == BASE and s["slots"][1]["verdict"] == "IMPROVED"
    assert s["verdict"] == ("BLOCKED" if problem == "external" else problem.upper())
    if problem == "external":
        assert s["phase"] == "HOLD"
    else:
        assert s["phase"] == "DIAGNOSE"
        assert develop(advice(s, "CORRECT"))["round"] == 2


def meter(s, job, **overrides):
    facts = dict(cause="isolated_meter", terminal=True, other_nine_ok=True,
                 later_healthy=True, isolated=True, no_independent_regression=True)
    return receipt(s, job, "fault", **{**facts, **overrides})


def test_meter_retest_replaces_only_one_slot_and_cannot_refund_or_retry_twice():
    s = pair()
    with pytest.raises(ValueError, match="isolation_unproven"):
        meter(s, B, later_healthy=False)
    s = report(meter(s, B), A)
    assert s["verdict"] == "BLOCKED" and s["phase"] == "DIAGNOSE"
    retry = advice(s, "RETEST")
    assert summary(retry)["launchable"] == [2]
    assert retry["slots"][0] == s["slots"][0] and retry["slots"][1]["previous_job"] == B
    with pytest.raises(ValueError, match="duplicate_job"):
        launch(retry, 2, B)
    retry = receipt(launch(retry, 2, C), C)
    assert retry["head"] == s["head"] and retry["round"] == 1
    assert summary(retry)["remaining"] == {"attempts": 30, "batches": 3, "commits": 2}
    assert report(retry, C)["base"] == s["head"]
    assert meter(retry, C)["phase"] == "HOLD"


def test_insufficient_budget_never_starts_a_partial_round_or_recycles_identifiers():
    for invalid in (dict(idle=False), dict(authorized=False), dict(parallel=True),
                    dict(parallel=3), dict(batches=1)):
        with pytest.raises(ValueError):
            start(**invalid)
    s = report(report(pair(batches=3), A), B)
    assert s["phase"] == "FINALIZE" and summary(s)["remaining"]["batches"] == 1
    with pytest.raises(ValueError):
        develop(s)
    with pytest.raises(ValueError, match="base_drift"):
        start(s)
    new = start(s, head=s["head"], base=s["base"], plans=[dict(plan=d, reference=rows(2)) for d in (D1, D2)])
    assert new["cycle"] == 2 and summary(new)["remaining"]["batches"] == 6
    with pytest.raises(ValueError, match="duplicate_job"):
        launch(develop(new), 1, A)


def test_new_cycle_keeps_each_accepted_replica_and_mixed_fault_preserves_regression():
    s = report(report(pair(digests=(D1, D1), batches=2), B, rows=rows(3)), A)
    with pytest.raises(ValueError, match="reference_mismatch"):
        start(s, base=s["base"], head=s["head"], plans=list(reversed(s["plans"])))
    assert start(s, base=s["base"], head=s["head"], plans=s["plans"])["cycle"] == 2

    s = receipt(pair(), B, "fault", cause="external", terminal=True)
    bad = rows()
    bad[1]["p2p"] = [5, 6]
    result = report(s, A, rows=bad)
    assert result["phase"] == "HOLD" and result["verdict"] == "REGRESSION"
    assert result["base"] == BASE
