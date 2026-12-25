"""Replay the first-cycle failure with synthetic IDs. No Portal, Git, browser or LLM."""

import json
from copy import deepcopy

import pytest

from scripts import desktop_loop
from scripts.desktop_policy import advance, summary

RULES, PLAN = "a" * 40, "b" * 64
B = "67bd6d1faf9a90d2c1e3b38c02e6cf5a832a311d"
PREVIOUS = "fa0f853aa870168cf0742493fa665352368eb3e8"


def rows():
    return [dict(id=f"T{i}", passed=i < 3, verified=i > 3, paired=i > 3, timeout=i <= 3,
                 f2p=[f, total], p2p=[p, p], chain=False)
            for i, (f, total, p) in enumerate([(3, 3, 4), (26, 26, 1821), (0, 364, 1),
                                               (48, 54, 33), (206, 349, 76)], 1)]


def migration():
    regressed = rows()
    regressed[1].update(passed=False, p2p=[1819, 1821])
    regressed[4]["f2p"][0] = 124
    return dict(event="adopt", at=0, rules=RULES, previous=PREVIOUS, base=B, plan=PLAN, history_verified=True,
                jobs=["1" * 32, "2" * 32], reference=rows(), rows=regressed)


def start(batches=10, commits=10):
    return advance(None, dict(event="start", at=0, rules=RULES, head=B, base=B, plan=PLAN,
                              reference=rows(), batches=batches, commits=commits))


def step(s, kind, **data):
    before = deepcopy(s)
    result = advance(s, {"event": kind, "at": s["revision"], **data})
    assert s == before
    return result


def issue(s, kind="ask", **data):
    return step(s, kind, nonce=f"{s['revision']:032x}", parent=s["head"], **data)


def resolve(s, action):
    wait = issue(s)
    return step(wait, "advice", receipt=dict(nonce=wait["nonce"], state="DIAGNOSED",
                                            base=s["head"], action=action, commit=None))


def develop(s, technique="T6", target="T6"):
    w = issue(s, "develop", technique=technique, target=target)
    c = f"{w['revision']:040x}"
    return step(w, "code", receipt=dict(nonce=w["nonce"], state="READY_FOR_RETEST", base=s["head"], commit=c),
                parents=[s["head"]], remote=c, scope_verified=True)


def launch(s, **override):
    data = dict(job=f"{s['revision'] + 200:032x}", head=s["head"], loaded=s["head"], idle=True, tested=True, plan=PLAN)
    return step(s, "launch", **{**data, **override})


def report(s, new, **override):
    data = dict(job=s["job"], head=s["head"], plan=PLAN, rows=new, audited=True, evidence=True, comparable=True)
    return step(s, "report", **{**data, **override})


def meter(s, **override):
    facts = dict(cause="isolated_meter", job=s["job"], terminal=True, other_nine_ok=True, isolated=True,
                 later_healthy=True, no_independent_regression=True)
    return step(s, "fault", **{**facts, **override})


def test_real_cli_handoff_preserves_failed_candidate_and_one_remaining_batch(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(desktop_loop, "ROOT", tmp_path / "runs/desktop-loop/v2")
    args = ["--cycle", "quality-v1"]

    def write(event):
        path = tmp_path / "event.json"
        path.write_text(json.dumps(event))
        assert desktop_loop.main(args + ["record", str(path)]) == 0
        result = json.loads(capsys.readouterr().out)
        assert result["recorded"]
        assert desktop_loop.main(args + ["status"]) == 0
        assert json.loads(capsys.readouterr().out) == {**result, "recorded": False}
        return result

    s = write(migration())
    assert (s["verdict"], s["phase"], s["base"], s["head"]) == ("REGRESSION", "DIAGNOSE", B, RULES)
    assert s["report"]["risks"] == ["T5:f2p_drop"]
    assert s["remaining"] == dict(commits=2, batches=1, attempts=10)
    n, m, a, c = "3" * 32, "4" * 32, "5" * 32, "6" * 40
    write(dict(event="ask", at=1, nonce=n, parent=RULES))
    advice = dict(nonce=n, state="DIAGNOSED", base=RULES, action="CORRECT", commit=None)
    assert write(dict(event="advice", at=2, receipt=advice))["phase"] == "CORRECT"
    s = write(dict(event="develop", at=3, nonce=m, parent=RULES, technique="T6", target="T6"))
    assert s["remaining"]["commits"] == 1
    receipt = dict(nonce=m, state="READY_FOR_RETEST", base=RULES, commit=c)
    s = write(dict(event="code", at=4, receipt=receipt, remote=c, parents=[RULES], scope_verified=True))
    assert s["base"] == B and s["head"] == c and s["remaining"]["commits"] == 1
    s = write(dict(event="launch", at=5, job=a, head=c, loaded=c, plan=PLAN, idle=True, tested=True))
    assert s["phase"] == "TRACK" and s["remaining"]["attempts"] == 0
    # Merely restoring the two tests does not demonstrate the T6 mechanism.
    s = write(dict(event="report", at=6, job=a, head=c, plan=PLAN, audited=True, rows=rows(),
                   comparable=True, evidence=True))
    assert (s["phase"], s["verdict"], s["base"]) == ("FINALIZE", "INCONCLUSIVE", B)


def test_quality_failure_never_unblocks_unchanged_retry_or_telemetry_fix():
    s = advance(None, migration())
    for action in ("RETEST", "FIX", "RESUME"):
        with pytest.raises(ValueError):
            resolve(s, action)
    s = resolve(s, "READ")
    with pytest.raises(ValueError, match="read_limit"):
        resolve(s, "READ")
    fix = resolve(s, "CORRECT")
    with pytest.raises(ValueError, match="target_drift"):
        develop(fix, target="observation")
    ready = develop(fix)
    with pytest.raises(ValueError, match="duplicate_job"):
        launch(ready, job=s["job"])
    done = report(launch(ready), migration()["rows"])
    assert done["verdict"] == "REGRESSION" and done["phase"] == "FINALIZE" and done["base"] == B
    with pytest.raises(ValueError):
        issue(done)


def test_metering_retest_only_once_even_on_different_job():
    run = launch(develop(start()))
    for fact in ("terminal", "other_nine_ok", "later_healthy", "isolated", "no_independent_regression"):
        with pytest.raises(ValueError):
            meter(run, **{fact: False})
    ready = resolve(meter(run), "RETEST")
    assert ready["phase"] == "PREFLIGHT" and ready["review_used"] and ready["used_commits"] == 1
    assert ready["head"] == run["head"]
    assert meter(launch(ready))["phase"] == "HOLD"


def test_same_job_readback_allowed_on_last_batch_and_no_new_credit():
    run = launch(develop(start(1, 1)))
    failure = dict(job=run["job"], cause="readback")
    resumed = resolve(step(run, "fault", **failure), "RESUME")
    assert resumed["job"] == run["job"] and summary(resumed)["remaining"]["attempts"] == 0
    with pytest.raises(ValueError, match="uncertain_delivery"):
        step(resumed, "undelivered", id=run["job"], confirmed_unsent=True)
    assert step(resumed, "fault", **failure)["phase"] == "HOLD"
    assert report(resumed, rows())["phase"] == "FINALIZE"


def test_inconclusive_replaces_then_switches_and_acceptance_rotates_base():
    s = start()
    for i in range(3):
        s = resolve(report(launch(develop(s)), rows()), "CORRECT")
        assert s["base"] == B and s["phase"] == ("CORRECT" if i < 2 else "RESELECT")
    with pytest.raises(ValueError):
        develop(s)
    better = rows()
    better[0].update(timeout=False, verified=True, paired=True)
    s = report(launch(develop(s, technique="T7", target="completion")), better)
    assert s["verdict"] == "IMPROVED" and s["phase"] == "PLAN" and s["base"] == s["head"] != B
    assert s["reference"] == better and s["corrections"] == 0
    worse = report(launch(develop(s)), rows())
    assert worse["base"] == s["head"] and "completed_down" in worse["report"]["reasons"]


def test_engineering_repair_does_not_promote_b_or_reset_recovery():
    r = launch(develop(start()))
    fault = step(r, "fault", cause="local_defect", job=r["job"])
    s = develop(resolve(fault, "FIX"))
    assert s["base"] == B and s["used_commits"] == 2 and s["repair_used"]
    assert step(s, "fault", cause="preflight", head=s["head"])["phase"] == "HOLD"
    another = launch(develop(start(2, 1)))
    assert resolve(step(another, "fault", cause="local_defect", job=another["job"]), "FIX")["phase"] == "FINALIZE"


def test_separate_nonce_remote_parent_and_deployment_checks():
    s = issue(start(), "develop", technique="T7", target="completion")
    n = s["nonce"]
    c = "9" * 40
    receipt = dict(nonce=n, state="READY_FOR_RETEST", base=B, commit=c)
    data = dict(receipt=receipt, remote=c, parents=[B], scope_verified=True)
    for override in (dict(parents=[B, RULES]), dict(scope_verified=False), dict(remote=B),
                     dict(receipt={**receipt, "nonce": "f" * 32}), dict(receipt={**receipt, "base": RULES})):
        with pytest.raises(ValueError):
            step(s, "code", **{**data, **override})
    ready = step(s, "code", **data)
    for override in (dict(tested=1), dict(idle=False), dict(plan="e" * 64), dict(loaded=B), dict(head=B)):
        with pytest.raises(ValueError):
            launch(ready, **override)
    run = launch(ready)
    for override in (dict(audited=False), dict(plan="0" * 64), dict(job="9" * 32), dict(head=B)):
        with pytest.raises(ValueError):
            report(run, rows(), **override)
    with pytest.raises(ValueError, match="duplicate_nonce"):
        step(report(run, rows()), "ask", nonce=n, parent=c)


def test_code_blocked_only_releases_when_confirmed_and_one_resubmission():
    s = start()
    for expected in ("SUPPLEMENT_CODE", "HOLD"):
        w = issue(s, "develop", technique="T6", target="T6")
        failure = dict(nonce=w["nonce"], base=B, state="BLOCKED", commit=None)
        with pytest.raises(ValueError):
            step(w, "code", receipt=failure, remote=B, no_pending=False)
        s = step(w, "code", receipt=failure, remote=B, no_pending=True)
        assert s["phase"] == expected and summary(s)["remaining"]["commits"] == 10


def test_no_budget_reset_or_unaudited_import():
    for override in (dict(rows=rows()), dict(previous="1" * 40), dict(jobs=["0" * 32] * 2),
                     dict(base=RULES), dict(at=True), dict(extra="raw")):
        with pytest.raises(ValueError):
            advance(None, {**migration(), **override})
    for value in (True, 0, 11):
        with pytest.raises(ValueError):
            start(batches=value)


def test_previous_blocked_batch_cannot_be_imported_as_audited_regression():
    current = rows()
    current[3]["paired"] = False
    with pytest.raises(ValueError, match="check_previous_verdict"):
        advance(None, {**migration(), "rows": current})
    with pytest.raises(ValueError, match="unconfirmed_history"):
        advance(None, {**migration(), "history_verified": False})


def test_recover_proven_unsent_once_without_releasing_or_doubling_reservation():
    run = launch(develop(start()))
    for wait in (issue(advance(None, migration())), issue(start(), "develop", technique="T6", target="T6"), run):
        token = wait.get("job") if wait["phase"] == "TRACK" else wait["nonce"]
        with pytest.raises(ValueError, match="uncertain_delivery"):
            step(wait, "undelivered", id=token, confirmed_unsent=False)
        resumed = step(wait, "undelivered", id=token, confirmed_unsent=True)
        assert summary(wait)["remaining"] == summary(resumed)["remaining"]
        with pytest.raises(ValueError, match="uncertain_delivery"):
            step(resumed, "undelivered", id=token, confirmed_unsent=True)


def test_last_credit_is_for_a_corrected_candidate_and_can_actually_advance_base():
    s = resolve(advance(None, migration()), "CORRECT")
    planned = develop(s)
    assert planned["head"] != B and "job" not in planned
    improved = rows()
    improved[3]["chain"] = improved[4]["chain"] = True
    improved[4]["f2p"][0] += 3
    result = report(launch(planned), improved)
    assert result["verdict"] == "IMPROVED" and result["base"] == planned["head"]
    assert result["phase"] == "FINALIZE" and result["report"]["linked_gains"] == 1


def test_preflight_scoped_repair_before_launch_counts_only_one_batch():
    corrected = develop(resolve(advance(None, migration()), "CORRECT"))
    fault = step(corrected, "fault", cause="preflight", head=corrected["head"])
    fixed = develop(resolve(fault, "FIX"))
    assert summary(fixed)["remaining"] == dict(commits=0, batches=1, attempts=10)
    assert fixed["base"] == B and fixed["head"] != corrected["head"]
    result = report(launch(fixed), rows())
    assert result["phase"] == "FINALIZE" and result["verdict"] == "INCONCLUSIVE"
