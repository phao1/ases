"""Exercise a bounded v4 cycle without a browser, worker or model."""

from copy import deepcopy

import pytest

from scripts import desktop_parallel as v3
from scripts.desktop_capabilities import ROUTE
from scripts.desktop_handoff import render
from scripts.desktop_loop import _Error
from scripts.desktop_route import PREDECESSOR, advance, draft, summary

B, R4, D = "b" * 40, "4" * 40, "d" * 64
OLD_JOB = "a" * 32


def rows(completed=0):
    return [dict(id=f"T{i}", f2p=[5 if i <= completed else 3, 5], p2p=[5, 5],
                 passed=i <= completed, verified=True, timeout=False, paired=True, chain=False)
            for i in range(1, 6)]


def proof(tech):
    facts = {
        "T3": dict(plan_step=1, first_change_step=3, adopt_step=4, source_verified=True),
        "T7": dict(answer_step=3, adopt_step=4, claim_verified=True),
        "T1": dict(archive_step=1, reuse_step=4, version_verified=True, saved_input_tokens=1200),
    }[tech]
    return [dict(id=f"T{i}", eligible=True, last_change_step=5, verified_test_step=8, done_step=9, **facts)
            for i in range(1, 6)]


def legacy():
    state = v3.advance(None, dict(event="start", at=0, rules="3"*40, head="3"*40, base=B, parallel=2,
                                  plans=[dict(plan=D, reference=rows())]*2, authorized=True, idle=True,
                                  batches=6, commits=3))
    state.update(phase="FINALIZE", head=PREDECESSOR, revision=30, jobs=[OLD_JOB])
    state["seen_heads"].append(PREDECESSOR)
    return state


def start(old=None, **changes):
    old = old or legacy()
    event = dict(draft(old, R4), authorized=True, idle=True)
    return advance(None, {**event, **changes}, old)


def step(s, kind, **fields):
    before = deepcopy(s)
    try:
        return advance(s, dict(at=s["revision"], event=kind, **fields), None)
    finally:
        assert before == s


def develop(s, tech):
    return step(s, "develop", nonce=f"{s['revision']:032x}", parent=s["head"], technique=tech,
                target="completion")


def code(s):
    c = f"{s['revision']:040x}"
    receipt = dict(nonce=s["nonce"], base=s["head"], commit=c, state="READY_FOR_RETEST")
    return step(s, "code", receipt=receipt, remote=c, parents=[s["head"]], scope_verified=True)


def launch(s, slot):
    job = f"{500+s['revision']:032x}"
    s = step(s, "launch", slot=slot, job=job, plan=D, head=s["head"], loaded=s["head"],
             exclusive=True, tested=True)
    return step(s, "received", job=job, plan=D, head=s["head"])


def pair(s):
    return launch(launch(code(s), 1), 2)


def submit(s, slot, n, **changes):
    fields = dict(job=s["slots"][slot-1]["job"], head=s["head"], plan=D, audited=True,
                  rows=rows(n), comparable=True, proof=proof(s["technique"]))
    return step(s, "report", **{**fields, **changes})


def ask(s):
    return step(s, "ask", parent=s["head"], nonce=f"{s['revision']:032x}")


def advice(s, action):
    return step(s, "advice", receipt=dict(nonce=s["nonce"], base=s["head"],
                                          commit=None, state="DIAGNOSED", action=action))


def test_cannot_reset_legacy_baseline_or_grant_more_credit():
    old = legacy()
    old["base"] = PREDECESSOR
    old["plans"][1]["reference"] = rows(1)
    s = start(old)
    assert s["base"] == PREDECESSOR and s["plans"][1]["reference"] == rows(1)
    assert s["head"] == R4 and s["plans"][0]["reference"] == rows()
    for override in ({"base": B}, {"head": B}, {"batches": 8}, {"commits": 3.0}, {"authorized": False}):
        with pytest.raises(ValueError):
            start(old, **override)
    with pytest.raises(ValueError, match="duplicate_nonce"):
        step(s, "develop", nonce=OLD_JOB, parent=R4, technique="T3", target="completion")
    with pytest.raises(ValueError, match="cycle_already_created"):
        step(s, "start")
    old["head"] = "e"*40
    with pytest.raises(ValueError, match="v3_mismatch"):
        start(old)


def test_all_three_stages_preserve_per_slot_acceptance_and_bind_the_handoff():
    s = start()
    for n, tech in enumerate(ROUTE, 1):
        assert summary(s)["next_technique"] == tech
        before = s["base"]
        s = develop(s, tech)
        text = render(s)
        assert f"EXP-{7+n:03}" in text and s["nonce"] in text and s["base"] in text
        assert "<N>" not in text and "<P>" not in text and D not in text and OLD_JOB not in text
        assert all(job not in text for job in s["jobs"])
        assert summary(s)["proof_fields"][-1] in text
        s = submit(pair(s), 2, n)
        assert s["phase"] == "TRACK" and s["base"] == before
        with pytest.raises(ValueError):
            develop(s, tech)
        s = submit(s, 1, n)
        assert s["verdict"] == "IMPROVED" and s["base"] == s["head"]
        assert len(s["history"]) == n
        report = s["history"][-1]["results"][0]["report"]
        assert report["capability"]["chains"] == 5 and report["t6_chains"] == 0
        assert report["current"]["completed"] - report["baseline"]["completed"] == 1
    assert s["phase"] == "FINALIZE" and summary(s)["next_technique"] is None
    assert summary(s)["remaining"] == {"commits": 0, "batches": 0, "attempts": 0}
    with pytest.raises(_Error, match="prompt_unavailable"):
        render(s)


def test_reject_one_slot_then_reselect_without_losing_the_accepted_base():
    with pytest.raises(ValueError, match="route_mismatch"):
        develop(start(), "T8")
    s = pair(develop(start(), "T3"))
    with pytest.raises(ValueError, match="invalid_fields"):
        submit(s, 1, 1, evidence=True)
    regression = rows(1)
    regression[4]["p2p"] = [4, 5]
    s = submit(submit(s, 2, 1), 1, 1, rows=regression)
    assert s["verdict"] == "REGRESSION" and s["base"] == B
    s = ask(s)
    assert "RESELECT" in render(s)
    s = ask(advice(s, "READ"))
    assert "不能再次 READ" in render(s)
    with pytest.raises(ValueError, match="read_limit"):
        advice(s, "READ")
    with pytest.raises(ValueError, match="use_reselect"):
        advice(s, "CORRECT")
    with pytest.raises(ValueError, match="receipt_mismatch"):
        step(s, "advice", receipt=dict(nonce=OLD_JOB, base=s["head"], commit=None,
                                       state="DIAGNOSED", action="RESELECT"))
    s = advice(s, "RESELECT")
    assert s["phase"] == "RESELECT" and s["head"] != s["base"]
    with pytest.raises(ValueError, match="route_mismatch"):
        develop(s, "T3")
    s = pair(develop(s, "T7"))
    partial = proof("T7")
    for row in partial[1:]:
        row["claim_verified"] = None
    s = submit(submit(s, 1, 1, proof=partial), 2, 1)
    assert s["verdict"] == "INCONCLUSIVE" and s["base"] == B
    assert s["slots"][0]["report"]["capability"]["unknown"] == 4
    s = pair(develop(advice(ask(s), "RESELECT"), "T1"))
    s = submit(submit(s, 2, 1, comparable=False), 1, 1)
    assert s["phase"] == "FINALIZE" and s["base"] == B
    assert [h["verdict"] for h in s["history"]] == ["REGRESSION", "INCONCLUSIVE", "INCONCLUSIVE"]


def test_more_completions_cannot_hide_three_timeouts_or_no_adoption():
    old = legacy()
    for plan in old["plans"]:
        for row in plan["reference"][2:]:
            row.update(verified=False, paired=False, timeout=True)
    s = pair(develop(start(old), "T3"))
    current = rows(1)
    for row in current[2:]:
        row.update(verified=False, paired=False, timeout=True)
    s = submit(s, 1, 1, rows=current)
    assert "timeouts_above_two" in s["slots"][0]["report"]["capability"]["reasons"]
    s = submit(s, 2, 0)
    assert s["base"] == B and s["verdict"] == "INCONCLUSIVE"


def test_retest_and_repair_never_reset_budget_or_advance_the_technique():
    s = pair(develop(start(), "T3"))
    failed = s["slots"][0]["job"]
    s = step(s, "fault", job=failed, head=s["head"], plan=D, terminal=True,
             cause="isolated_meter", other_nine_ok=True, later_healthy=True, isolated=True,
             no_independent_regression=True)
    s = ask(submit(s, 2, 1))
    with pytest.raises(ValueError, match="wrong_remedy"):
        advice(s, "RESELECT")
    s = advice(s, "RETEST")
    assert summary(s)["launchable"] == [1]
    s = submit(launch(s, 1), 1, 1)
    assert s["base"] == s["head"] and summary(s)["remaining"]["batches"] == 3
    s = code(develop(s, "T7"))
    s = step(s, "fault", head=s["head"], cause="preflight")
    s = develop(advice(ask(s), "FIX"), "T7")
    assert "工程修复" in render(s) and "研发片段" not in render(s)
    s = submit(submit(launch(launch(code(s), 1), 2), 1, 2), 2, 2)
    assert s["phase"] == "FINALIZE" and summary(s)["remaining"]["batches"] == 1
    assert summary(s)["remaining"]["commits"] == 0


def test_reselected_technique_can_amend_one_confirmed_unsubmitted_request():
    s = pair(develop(start(), "T3"))
    s = submit(submit(s, 1, 0), 2, 0)
    s = develop(advice(ask(s), "RESELECT"), "T7")

    def no_commit(waiting):
        return step(waiting, "code", remote=waiting["head"], no_pending=True, receipt={
            "nonce": waiting["nonce"], "base": waiting["head"], "state": "BLOCKED", "commit": None})

    retry = no_commit(s)
    assert retry["phase"] == "SUPPLEMENT_CODE"
    with pytest.raises(ValueError, match="route_mismatch"):
        develop(retry, "T1")
    revised = develop(retry, "T7")
    assert revised["phase"] == "WAIT_CODE" and revised["nonce"] != s["nonce"]
    assert summary(revised)["remaining"] == summary(s)["remaining"]
    assert no_commit(revised)["phase"] == "HOLD"
    assert code(revised)["phase"] == "PREFLIGHT"
