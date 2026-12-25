"""Offline DSH comparison of two audited paired5 batches. Never changes an Eval grade."""

_IDS = ("T1", "T2", "T3", "T4", "T5")
_FLAGS = ("passed", "verified", "timeout", "paired")
_FIELDS = {"id", "f2p", "p2p", *_FLAGS, "chain", "p2p_new_failure"}


def _score(value: object) -> bool:
    return (isinstance(value, list) and len(value) == 2
            and all(type(n) is int for n in value) and 0 <= value[0] <= value[1] and value[1] > 0)


def valid_rows(rows: list, *, baseline: bool = False) -> bool:
    """Only anonymized task IDs, bounded test counts and real booleans may enter the journal."""
    if not isinstance(rows, list) or len(rows) != len(_IDS):
        return False
    seen = set()
    for row in rows:
        if not isinstance(row, dict) or row.keys() - _FIELDS or row.get("id") not in _IDS or row["id"] in seen:
            return False
        if not all(_score(row.get(k)) for k in ("f2p", "p2p")):
            return False
        if not all(type(row.get(k)) is bool for k in _FLAGS):
            return False
        if type(row.get("p2p_new_failure", False)) is not bool or type(row.get("chain", False)) is not bool:
            return False
        if not baseline and "chain" not in row:
            return False
        if (row["verified"] and row["timeout"]) or (row["paired"] and not row["verified"]):
            return False
        seen.add(row["id"])
    return True


def _counts(rows: dict[str, dict]) -> dict[str, int]:
    return {
        "passed": sum(r["passed"] for r in rows.values()),
        "completed": sum(r["passed"] and r["verified"] for r in rows.values()),
        "timeouts": sum(r["timeout"] for r in rows.values()),
        "paired": sum(r["paired"] for r in rows.values()),
    }


def assess(baseline: list, current: list, *, target: str, evidence: bool, comparable: bool) -> dict:
    """Use verified DSH facts only. The caller separately checks plan identity and metering.

    The platform may credit a patch after timeout. Protect that grade by task, but
    count a completion only where the same ASES attempt also passed execution checks.
    """
    if target not in ("T6", "completion", "observation") or type(evidence) is not bool or type(comparable) is not bool:
        raise ValueError("invalid_quality_controls")
    if not valid_rows(baseline, baseline=True) or not valid_rows(current):
        return {"verdict": "BLOCKED", "reasons": ["invalid_rows"], "risks": []}

    old, new = ({row["id"]: row for row in rows} for rows in (baseline, current))
    before, after = _counts(old), _counts(new)
    regressions, missing, risks = [], [], []
    chains = linked_gains = 0
    for task in _IDS:
        b, c = old[task], new[task]
        if b["passed"] and not c["passed"]:
            regressions.append(f"{task}:lost_pass")
        if c.get("p2p_new_failure") is True:
            regressions.append(f"{task}:p2p_regression")
        elif b["p2p"][1] != c["p2p"][1]:
            missing.append(f"{task}:p2p_total_changed")
        elif c["p2p"][0] < b["p2p"][0]:
            regressions.append(f"{task}:p2p_regression")
        elif b["p2p"][0] < b["p2p"][1] and c.get("p2p_new_failure") is not False:
            # An old failure may have disappeared while a different test broke.
            missing.append(f"{task}:p2p_identity_unknown")
        if b["f2p"][1] != c["f2p"][1]:
            missing.append(f"{task}:f2p_total_changed")
        else:
            if c["f2p"][0] < b["f2p"][0]:
                risks.append(f"{task}:f2p_drop")
            if c["chain"]:
                chains += 1
                linked_gains += c["f2p"][0] > b["f2p"][0]

    if after["completed"] < before["completed"]:
        regressions.append("completed_down")
    if after["timeouts"] > before["timeouts"]:
        regressions.append("timeouts_up")
    if after["paired"] < before["paired"]:
        regressions.append("pairs_down")
    summary = {"baseline": before, "current": after, "risks": risks}
    if missing:
        return {**summary, "verdict": "REGRESSION" if regressions else "BLOCKED",
                "reasons": regressions + missing}
    summary.update(chains=chains, linked_gains=linked_gains)
    if regressions:
        return {**summary, "verdict": "REGRESSION", "reasons": regressions}

    gaps = []
    if not evidence:
        gaps.append("evidence_missing")
    if not comparable:
        gaps.append("attribution_unclear")
    if target == "T6":
        if chains < 2:
            gaps.append("chains_below_two")
        if linked_gains < 1:
            gaps.append("no_linked_gain")
    if target == "completion" and after["completed"] <= before["completed"]:
        gaps.append("no_completion_gain")
    if gaps:
        return {**summary, "verdict": "INCONCLUSIVE", "reasons": gaps}
    verdict = "OBSERVABILITY_IMPROVED" if target == "observation" else "IMPROVED"
    return {**summary, "verdict": verdict, "reasons": []}
