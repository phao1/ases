"""Frozen v4 capability sequence on top of the v3 delivery and budget protocol."""

from copy import deepcopy

from scripts import desktop_parallel as parallel
from scripts.desktop_capabilities import PROOF_FIELDS, ROUTE, measure
from scripts.desktop_policy import _fields, _hex, _receipt, _require

# The v4 workflow release is a direct child of EXP-007. DSH checks that Git edge
# and scope before adopting the release. The evaluated version is not necessarily B.
PREDECESSOR = "4ff14c7542d560bf7a2352ff6c007cf1190c5ad3"
REPLICAS = 2


def draft(legacy: dict | None, rules: str) -> dict:
    """Never take a new reference, a task list or a budget from a browser reply."""
    _require(legacy is not None and legacy["phase"] == "FINALIZE", "v3_not_closed")
    _require(legacy["head"] == PREDECESSOR and len(legacy["plans"]) == REPLICAS
             and len({p["plan"] for p in legacy["plans"]}) == 1, "v3_mismatch")
    _require(_hex(rules) not in legacy["seen_heads"], "invalid_release")
    return dict(event="start", at=0, rules=rules, head=rules, previous=legacy["head"],
                previous_revision=legacy["revision"], base=legacy["base"], parallel=REPLICAS,
                batches=len(ROUTE) * REPLICAS, commits=len(ROUTE), authorized=False, idle=False)


def _start(legacy: dict | None, event: dict) -> dict:
    expected = draft(legacy, event["rules"])
    assert legacy is not None
    _require(event.get("authorized") is True and event.get("idle") is True, "cycle_not_authorized")
    expected.update(authorized=True, idle=True)
    _require(expected == event and all(type(event[k]) is type(v) for k, v in expected.items()),
             "start_mismatch")
    # Only the workflow head advances. Reuse the accepted per-slot references
    # in order, and carry over v3's previously consumed identifiers, not its costs.
    start = {k: v for k, v in event.items() if k not in ("previous", "previous_revision")}
    previous = dict(legacy, head=event["rules"], revision=0)
    state = parallel.advance(previous, dict(start, plans=legacy["plans"]))
    state["seen_heads"].append(event["rules"])
    state.update(initial_base=legacy["base"], stage=0, history=[])
    return state


def _reselect(previous: dict, event: dict) -> dict:
    """One failed capability trial cannot spend the next capability's allocation."""
    _fields(event, "at event receipt")
    _require(previous["phase"] == "WAIT_DIAGNOSIS"
             and previous["verdict"] in ("REGRESSION", "INCONCLUSIVE"), "wrong_remedy")
    _receipt(previous, event["receipt"], diagnostic=True)
    state = deepcopy(previous)
    state["revision"] += 1
    state["stage"] += 1
    state["phase"] = ("RESELECT" if state["stage"] < len(ROUTE) and parallel._can_fund_round(state)
                      else "FINALIZE")
    return state


def _report(previous: dict, event: dict) -> dict:
    _fields(event, "event at job head plan audited rows proof comparable")
    slot = next((s for s in previous["slots"] if s.get("job") == event["job"]), None)
    _require(slot is not None, "wrong_job")
    index = slot["slot"] - 1
    reference = previous["plans"][index]["reference"]
    rows = event["rows"]
    proof = measure(previous["technique"], reference, rows, event["proof"])
    # Original completion and regression gates still apply. Retain the T8
    # absolute floors even when the old reference itself falls short of them.
    if sum(r["timeout"] for r in rows) > 2:
        proof["reasons"].append("timeouts_above_two")
    if sum(r["paired"] for r in rows) < 2:
        proof["reasons"].append("pairs_below_two")
    proof["evidence"] = not proof["reasons"]
    checked = {k: v for k, v in event.items() if k != "proof"}
    state = parallel.advance(previous, dict(checked, evidence=proof["evidence"]))
    report = state["slots"][index]["report"]
    # Legacy chain counts describe named T6 tests, never a v4 mechanism.
    report["t6_chains"] = report.pop("chains", None)
    report["t6_linked_gains"] = report.pop("linked_gains", None)
    report["capability"] = proof
    return state


def advance(previous: dict | None, event: dict, legacy: dict | None) -> dict:
    """Replay one verified intent or receipt. No code, browser or Git side effects."""
    _require(isinstance(event, dict))
    _require(type(event.get("at")) is int and event["at"] == (previous["revision"] if previous else 0),
             "stale_revision")
    kind = event["event"]
    if previous is None:
        _require(kind == "start", "missing_start")
        return _start(legacy, event)
    _require(kind != "start", "cycle_already_created")
    if kind == "develop":
        stage = previous["stage"]
        _require(stage < len(ROUTE) and event.get("technique") == ROUTE[stage]
                 and event.get("target") == "completion", "route_mismatch")
    if kind == "advice":
        receipt = event.get("receipt")
        _require(isinstance(receipt, dict))
        if receipt.get("action") == "RESELECT":
            return _reselect(previous, event)
        _require(receipt.get("action") != "CORRECT", "use_reselect")
    if kind == "report":
        _require(previous["phase"] == "TRACK", "unexpected_event")
        state = _report(previous, event)
    elif kind == "develop" and previous["phase"] == "SUPPLEMENT_CODE" and previous["mode"] == "RESELECT":
        # The new direction was already checked when reserving the first N.
        # Its sole revision must keep that direction, not select a third one.
        state = parallel.advance(dict(previous, mode="PLAN"), event)
    else:
        state = parallel.advance(previous, event)
    if previous["phase"] == "TRACK" and state["phase"] != "TRACK":
        state["history"].append({
            "round": state["round"], "technique": state["technique"], "candidate": state["candidate"],
            "before": previous["base"], "after": state["base"], "verdict": state["verdict"],
            "results": [{k: s[k] for k in ("slot", "verdict", "cause", "report") if k in s}
                        for s in state["slots"]],
        })
        if state["verdict"] == "IMPROVED":
            state["stage"] += 1
    return state


def summary(state: dict | None) -> dict:
    info = parallel.summary(state)
    info["route"] = list(ROUTE)
    stage = state["stage"] if state else 0
    if info["phase"] in ("HOLD", "FINALIZE") or stage >= len(ROUTE):
        info["next_technique"] = None
    else:
        info["next_technique"] = ROUTE[stage]
        info["proof_fields"] = list(PROOF_FIELDS[ROUTE[stage]])
    return info
