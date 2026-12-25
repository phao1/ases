"""One serial development stream, multiple independent paired5 jobs per candidate."""

from copy import deepcopy

from scripts import desktop_policy as serial
from scripts.desktop_policy import _budget, _fields, _hex, _require
from scripts.desktop_quality import assess, valid_rows

_LIVE = ("RESERVED", "TRACK")
_ACCEPT = ("IMPROVED", "OBSERVABILITY_IMPROVED")


def _can_fund_round(s: dict) -> bool:
    left = _budget(s)
    return left["commits"] > 0 and left["batches"] >= len(s["plans"])


def _start(previous: dict | None, e: dict) -> dict:
    _fields(e, "rules head base plans parallel batches commits authorized idle")
    _require(e["authorized"] is True and e["idle"] is True, "cycle_not_authorized")
    plans = e["plans"]
    _require(isinstance(plans, list) and 1 <= len(plans) <= 10
             and type(e["parallel"]) is int and 1 <= e["parallel"] <= len(plans), "invalid_parallelism")
    references = {}
    previous_refs = {}
    if previous:
        _require(previous["phase"] == "FINALIZE", "cycle_in_progress")
        _require((e["base"], e["head"]) == (previous["base"], previous["head"]), "base_drift")
        for plan in previous["plans"]:
            previous_refs.setdefault(plan["plan"], []).append(plan["reference"])
    for plan in plans:
        _fields(plan, "plan reference")
        digest = _hex(plan["plan"], 64)
        _require(valid_rows(plan["reference"], baseline=True), "invalid_reference")
        # Preserve the accepted results of repeated plans in their original order.
        # New replicas can only start from a common reference, never a chosen best run.
        if previous_refs.get(digest):
            _require(previous_refs[digest].pop(0) == plan["reference"], "reference_mismatch")
            references.setdefault(digest, plan["reference"])
        else:
            _require(references.setdefault(digest, plan["reference"]) == plan["reference"], "reference_mismatch")
    initial = {key: e[key] for key in ("rules", "head", "base", "batches", "commits")}
    s = serial.advance(None, {"event": "start", "at": 0, **initial, **plans[0]})
    s.update(plans=[dict(plan) for plan in plans], parallel=e["parallel"], slots=[], cycle=1, round=0)
    _require(_can_fund_round(s), "insufficient_round_budget")
    if previous:
        # Protect identifiers across cycles without charging last cycle's jobs again.
        s["nonces"] = previous["nonces"] + previous["jobs"]
        s["seen_heads"] = previous["seen_heads"].copy()
        s["cycle"] = previous["cycle"] + 1
    return s


def _slots(s: dict) -> list[dict]:
    return [{"slot": i, "plan": plan["plan"], "state": "QUEUED"} for i, plan in enumerate(s["plans"], 1)]


def _live(s: dict) -> list[dict]:
    return [slot for slot in s["slots"] if slot["state"] in _LIVE]


def _available(s: dict) -> list[int]:
    if s["phase"] not in ("PREFLIGHT", "TRACK"):
        return []
    free = min(s["parallel"] - len(_live(s)), _budget(s)["batches"])
    return [slot["slot"] for slot in s["slots"] if slot["state"] == "QUEUED"][:free]


def summary(s: dict | None) -> dict:
    if s is None:
        return {"revision": 0, "phase": "EMPTY"}
    info = serial.summary(s)
    for key in ("plan", "plans", "job", "delivery_recovered"):
        info.pop(key, None)
    slots = [{k: v for k, v in slot.items() if k != "rows"} for slot in s["slots"]]
    return {**info, "slots": slots, "plans": [p["plan"] for p in s["plans"]],
            "launchable": _available(s), "active": [slot["job"] for slot in _live(s)]}


def _launch(s: dict, e: dict) -> None:
    _fields(e, "slot job head loaded plan tested exclusive")
    i = e["slot"]
    _require(type(i) is int and i in _available(s), "slot_unavailable")
    slot = s["slots"][i - 1]
    _require(e["head"] == s["head"] == s["candidate"] == e["loaded"] and e["plan"] == slot["plan"]
             and e["tested"] is True and e["exclusive"] is True, "preflight_failed")
    job = _hex(e["job"], 32)
    _require(job not in s["jobs"] and job not in s["nonces"], "duplicate_job")
    s["jobs"].append(job)
    slot.update(job=job, state="RESERVED", readback_used=False, delivery_recovered=False)
    s["phase"] = "TRACK"


def _settle(s: dict) -> None:
    """Only the last terminal receipt can advance the shared code or baseline."""
    slots = s["slots"]
    if any(slot["state"] in (*_LIVE, "QUEUED") for slot in slots):
        return
    verdicts = [slot["verdict"] for slot in slots]
    blocked = [slot for slot in slots if slot["verdict"] == "BLOCKED"]
    if "REGRESSION" in verdicts:
        serial._diagnose(s, "REGRESSION", "quality")
        if any(slot["cause"] == "external" for slot in blocked):
            s.update(phase="HOLD", reason="external")
    elif blocked:
        reason = blocked[0]["cause"] if len(blocked) == 1 else "external"
        serial._diagnose(s, "BLOCKED", reason)
        if (reason == "external" or reason == "isolated_meter" and s["review_used"]
                or reason == "local_defect" and s["repair_used"]):
            s["phase"] = "HOLD"
    elif all(verdict in _ACCEPT for verdict in verdicts):
        for plan, slot in zip(s["plans"], slots, strict=True):
            plan["reference"] = slot["rows"]
        s.update(base=s["candidate"], reference=s["plans"][0]["reference"], verdict=verdicts[0],
                 phase="PLAN", corrections=0, reason="accepted")
    else:
        serial._diagnose(s, "INCONCLUSIVE", "quality")
    if s["phase"] == "PLAN" and not _can_fund_round(s):
        s["phase"] = "FINALIZE"


def _track(s: dict, kind: str, e: dict) -> None:
    _require(kind in ("received", "undelivered", "readback", "report", "fault"), "unexpected_event")
    job = e.get("job")
    slot = next((item for item in _live(s) if item["job"] == job), None)
    _require(slot is not None, "wrong_job")
    if kind == "undelivered":
        _fields(e, "job confirmed_unsent")
        _require(slot["state"] == "RESERVED" and not slot["delivery_recovered"]
                 and e["confirmed_unsent"] is True, "uncertain_delivery")
        slot["delivery_recovered"] = True
        return
    _require(e.get("head") == s["candidate"] and e.get("plan") == slot["plan"], "identity_mismatch")
    if kind == "received":
        _fields(e, "job head plan")
        _require(slot["state"] == "RESERVED", "already_received")
        slot["state"] = "TRACK"
        return
    _require(slot["state"] == "TRACK", "unconfirmed_delivery")
    if kind == "readback":
        _fields(e, "job head plan missing")
        _require(not slot["readback_used"] and e["missing"] is True, "readback_denied")
        slot["readback_used"] = True
        return
    if kind == "report":
        _fields(e, "job head plan audited rows evidence comparable")
        _require(e["audited"] is True, "audit_failed")
        reference = s["plans"][slot["slot"] - 1]["reference"]
        report = assess(reference, e["rows"], target=s["target"], evidence=e["evidence"],
                        comparable=e["comparable"])
        _require(report["verdict"] != "BLOCKED", "incomplete_report")
        slot.update(state="REPORTED", verdict=report["verdict"], report=report, rows=e["rows"])
    else:  # fault
        _require(e.get("terminal") is True, "not_terminal")
        if e.get("cause") != "isolated_meter":
            e.pop("terminal")
        e.pop("head")
        e.pop("plan")
        _require(e.get("cause") != "readback", "use_readback")
        # Reuse v2's isolation requirements without changing the other jobs' phase.
        serial._fault({**s, "job": job}, e)
        slot.update(state="BLOCKED", verdict="BLOCKED", cause=e["cause"])
    _settle(s)


def advance(previous: dict | None, event: dict) -> dict:
    """Apply an intent or receipt atomically. Never perform the external action."""
    _require(isinstance(event, dict))
    e = deepcopy(event)
    at, kind = e.pop("at", None), e.pop("event", None)
    _require(type(at) is int and at == (previous["revision"] if previous else 0), "stale_revision")
    if kind == "start":
        s = _start(previous, e)
    else:
        _require(previous is not None, "missing_start")
        phase = previous["phase"]
        if kind == "launch" and phase in ("PREFLIGHT", "TRACK"):
            s = deepcopy(previous)
            _launch(s, e)
        elif phase == "TRACK":
            s = deepcopy(previous)
            _track(s, kind, e)
        else:
            # Serial code, diagnosis and preflight receipt checks stay identical to v2.
            if kind == "develop":
                _require(_can_fund_round(previous), "insufficient_round_budget")
            s = serial.advance(previous, event)
            if kind == "code" and s["phase"] == "PREFLIGHT":
                s.update(slots=_slots(s), round=s["round"] + 1, verdict="PENDING", reason="candidate")
            elif kind == "advice" and s["phase"] == "PREFLIGHT":
                # Only the single isolated control failure can be replaced. The original
                # reservation and verdict remain in the journal and count against budget.
                failed, = [slot for slot in s["slots"] if slot["state"] == "BLOCKED"]
                failed.update(previous_job=failed.pop("job"), state="QUEUED")
                failed.pop("verdict")
                failed.pop("cause")
            if s["phase"] in ("CORRECT", "REPAIR", "RESELECT") and not _can_fund_round(s):
                s["phase"] = "FINALIZE"
    s["revision"] = at + 1
    return s
