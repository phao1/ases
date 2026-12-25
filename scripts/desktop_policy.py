"""Replayable decisions for DSH. No network, shell commands, credentials or model calls."""

from copy import deepcopy
import re

from scripts.desktop_quality import assess, valid_rows

_TARGETS = ("T6", "completion", "observation")
# Only a checked-in workflow upgrade may import the two completed batches.
_PREVIOUS = "fa0f853aa870168cf0742493fa665352368eb3e8"
_BASE = "67bd6d1faf9a90d2c1e3b38c02e6cf5a832a311d"


def _require(ok: object, reason: str = "invalid_event") -> None:
    if not ok:
        raise ValueError(reason)


def _fields(data: dict, names: str) -> None:
    _require(set(data) == set(names.split()), "invalid_fields")


def _hex(value: object, length: int = 40) -> str:
    _require(isinstance(value, str) and re.fullmatch(r"[0-9a-f]{%d}" % length, value), "invalid_id")
    return value


def _budget(s: dict) -> dict:
    batches = s["batches"] - len(s["jobs"])
    commits = s["commits"] - s["used_commits"] - int(s["phase"] == "WAIT_CODE")
    return {"batches": batches, "attempts": batches * 10, "commits": commits}


def summary(state: dict | None) -> dict:
    if state is None:
        return {"revision": 0, "phase": "EMPTY"}
    return {**{k: v for k, v in state.items() if k not in ("reference", "jobs", "nonces", "seen_heads")},
            "remaining": _budget(state)}


def _initial(event: str, e: dict) -> dict:
    common = "rules base plan reference"
    if event == "adopt":
        _fields(e, common + " previous jobs rows history_verified")
        _require(e["history_verified"] is True, "unconfirmed_history")
        _require(e["previous"] == _PREVIOUS and e["base"] == _BASE and e["rules"] not in (_PREVIOUS, _BASE))
        jobs = e["jobs"]
        _require(isinstance(jobs, list) and len(jobs) == 2 and _hex(jobs[0], 32) != _hex(jobs[1], 32))
        batches = commits = 3
    else:
        _require(event == "start", "missing_start")
        _fields(e, common + " head batches commits")
        jobs = []
        batches, commits = e["batches"], e["commits"]
        _require(all(type(n) is int and 1 <= n <= 10 for n in (batches, commits)), "invalid_limits")
    reference = e["reference"]
    _require(valid_rows(reference, baseline=True), "invalid_reference")
    head = _hex(e.get("head", e["rules"]))
    s = dict(phase="PLAN", base=_hex(e["base"]), head=head, rules=_hex(e["rules"]), plan=_hex(e["plan"], 64),
             reference=reference, jobs=jobs, nonces=[], seen_heads=[e["base"], head], batches=batches,
             commits=commits, used_commits=0, corrections=0, review_used=False, repair_used=False,
             extra_read=False, retry_code=False, verdict="NONE")
    if event == "adopt":
        report = assess(reference, e["rows"], target="T6", evidence=False, comparable=True)
        # An old blocked control can lower paired count on its own. Never import
        # that as an audited regression in the solver.
        _require(report["verdict"] == "REGRESSION" and "chains" in report
                 and any(reason.endswith(":p2p_regression") for reason in report["reasons"]),
                 "check_previous_verdict")
        s.update(phase="DIAGNOSE", verdict="REGRESSION", reason="quality", report=report, technique="T6", target="T6",
                 job=jobs[-1], report_job=jobs[-1], candidate=_PREVIOUS, review_used=True, used_commits=1)
    return s


def _diagnose(s: dict, verdict: str, reason: str) -> None:
    if verdict == "BLOCKED":
        s.pop("report", None)
        s.pop("report_job", None)
    s.update(verdict=verdict, reason=reason, phase="DIAGNOSE", extra_read=False)
    if not _budget(s)["batches"] and reason != "readback":
        s["phase"] = "FINALIZE"


def _reserve(s: dict, e: dict) -> None:
    _require(e["parent"] == s["head"], "parent_mismatch")
    n = _hex(e["nonce"], 32)
    _require(n not in s["nonces"] and n not in s["jobs"], "duplicate_nonce")
    s["nonces"].append(n)
    s["nonce"] = n
    s["delivery_recovered"] = False


def _receipt(s: dict, r: dict, *, diagnostic: bool) -> None:
    _require(isinstance(r, dict))
    _fields(r, "nonce base state commit" + (" action" if diagnostic else ""))
    _require(r["nonce"] == s["nonce"] and r["base"] == s["head"], "receipt_mismatch")
    if diagnostic:
        _require(r["state"] == "DIAGNOSED" and r["commit"] is None, "receipt_mismatch")


def _advice(s: dict, e: dict) -> None:
    _fields(e, "receipt")
    r = e["receipt"]
    _receipt(s, r, diagnostic=True)
    action = r["action"]
    if action == "READ":
        _require(not s["extra_read"], "read_limit")
        s.update(phase="SUPPLEMENT", extra_read=True)
    elif action == "STOP":
        s["phase"] = "HOLD"
    elif action == "CORRECT":
        _require(s["verdict"] in ("REGRESSION", "INCONCLUSIVE"), "wrong_remedy")
        # After two unsuccessful replacements change the mechanism, not the acceptance bar.
        s["phase"] = "RESELECT" if s["corrections"] >= 2 else "CORRECT"
    elif action == "RETEST":
        _require(s["reason"] == "isolated_meter" and not s["review_used"], "retest_denied")
        s.pop("job", None)
        s.update(phase="PREFLIGHT", review_used=True)
    elif action == "FIX":
        _require(s["reason"] in ("local_defect", "preflight") and not s["repair_used"], "repair_denied")
        s.update(phase="REPAIR", repair_used=True)
    elif action == "RESUME":
        _require(s["reason"] == "readback", "resume_denied")
        s.update(phase="TRACK", readback_used=True, delivery_recovered=True)
    else:
        raise ValueError("invalid_advice")
    if s["phase"] in ("REPAIR", "CORRECT", "RESELECT") and not _budget(s)["commits"]:
        s["phase"] = "FINALIZE"


def _develop(s: dict, e: dict) -> None:
    _fields(e, "nonce parent technique target")
    _require(min(_budget(s).values()) > 0, "out_of_budget")
    tech, target = e["technique"], e["target"]
    _require(isinstance(tech, str) and re.fullmatch("T[1-8]", tech) and target in _TARGETS)
    _require(target != "T6" or tech == "T6")
    if s["phase"] in ("CORRECT", "REPAIR"):
        _require((tech, target) == (s["technique"], s["target"]), "target_drift")
    if s["phase"] == "RESELECT":
        _require(tech != s["technique"] and target != "observation", "change_direction")
    _reserve(s, e)
    s.update(mode=s["phase"], phase="WAIT_CODE", target=target, technique=tech)


def _code(s: dict, e: dict) -> None:
    r = e.get("receipt")
    _receipt(s, r, diagnostic=False)
    if r["state"] == "BLOCKED":
        _fields(e, "receipt remote no_pending")
        _require(r["commit"] is None and e["remote"] == s["head"] and e["no_pending"] is True)
        s.update(phase="HOLD" if s["retry_code"] else "SUPPLEMENT_CODE", retry_code=True)
        return
    _fields(e, "receipt remote parents scope_verified")
    commit = _hex(r["commit"])
    _require(r["state"] == "READY_FOR_RETEST" and e["remote"] == commit and commit not in s["seen_heads"]
             and e["parents"] == [s["head"]] and e["scope_verified"] is True, "code_not_verified")
    s["seen_heads"].append(commit)
    if s["mode"] != "REPAIR":
        s.update(review_used=False, repair_used=False,
                 corrections=s["corrections"] + 1 if s["mode"] == "CORRECT" else 0)
    s.pop("job", None)
    s.update(phase="PREFLIGHT", head=commit, candidate=commit, used_commits=s["used_commits"] + 1, retry_code=False)


def _launch(s: dict, e: dict) -> None:
    _fields(e, "job head plan tested loaded idle")
    _require(_budget(s)["batches"] > 0, "out_of_budget")
    _require(e["head"] == s["head"] == e["loaded"] and e["plan"] == s["plan"]
             and e["tested"] is True and e["idle"] is True, "preflight_failed")
    job = _hex(e["job"], 32)
    _require(job not in s["jobs"] and job not in s["nonces"], "duplicate_job")
    s["jobs"].append(job)
    s.update(phase="TRACK", job=job, candidate=s["head"], readback_used=False, delivery_recovered=False)


def _report(s: dict, e: dict) -> None:
    _fields(e, "job head plan audited rows evidence comparable")
    _require(e["job"] == s["job"] and e["head"] == s["candidate"] and e["plan"] == s["plan"]
             and e["audited"] is True, "audit_failed")
    rows = e["rows"]
    report = assess(s["reference"], rows, target=s["target"], evidence=e["evidence"], comparable=e["comparable"])
    verdict = report["verdict"]
    _require(verdict != "BLOCKED", "incomplete_report")
    s.update(report=report, verdict=verdict, report_job=s["job"])
    if verdict in ("IMPROVED", "OBSERVABILITY_IMPROVED"):
        s.update(base=s["candidate"], reference=rows, phase="PLAN" if min(_budget(s).values()) else "FINALIZE",
                 corrections=0, reason="accepted")
    else:
        _diagnose(s, verdict, "quality")


def _fault(s: dict, e: dict) -> None:
    cause = e.get("cause")
    if s["phase"] == "PREFLIGHT":
        _fields(e, "cause head")
        _require(cause == "preflight" and e["head"] == s["head"])
    else:
        _require(e.get("job") == s["job"], "wrong_job")
        if cause == "isolated_meter":
            _fields(e, "job cause terminal other_nine_ok later_healthy isolated no_independent_regression")
            _require(all(v is True for k, v in e.items() if k not in ("job", "cause")), "isolation_unproven")
        else:
            _fields(e, "job cause")
            _require(cause in ("readback", "local_defect", "external"))
    _diagnose(s, "BLOCKED", cause)
    if (cause == "isolated_meter" and s["review_used"]
            or cause in ("preflight", "local_defect") and s["repair_used"]
            or cause == "readback" and s["readback_used"]
            or cause == "external"):
        s["phase"] = "HOLD"


def advance(previous: dict | None, event: dict) -> dict:
    """One atomic decision. An intent reserves its slot BEFORE DSH sends or clicks."""
    _require(isinstance(event, dict))
    e = deepcopy(event)
    at = e.pop("at", None)
    _require(type(at) is int and at == (previous["revision"] if previous else 0), "stale_revision")
    kind = e.pop("event", None)
    if previous is None:
        s = _initial(kind, e)
    else:
        s = deepcopy(previous)
        phase = s["phase"]
        if phase in ("WAIT_DIAGNOSIS", "WAIT_CODE", "TRACK") and kind == "undelivered":
            _fields(e, "id confirmed_unsent")
            _require(not s["delivery_recovered"] and e["confirmed_unsent"] is True
                     and e["id"] == s["job" if phase == "TRACK" else "nonce"], "uncertain_delivery")
            s["delivery_recovered"] = True
        elif phase in ("DIAGNOSE", "SUPPLEMENT") and kind == "ask":
            _fields(e, "parent nonce")
            _reserve(s, e)
            s["phase"] = "WAIT_DIAGNOSIS"
        elif phase == "WAIT_DIAGNOSIS" and kind == "advice":
            _advice(s, e)
        elif phase in ("PLAN", "CORRECT", "REPAIR", "RESELECT", "SUPPLEMENT_CODE") and kind == "develop":
            if phase == "SUPPLEMENT_CODE":
                s["phase"] = s["mode"]
                _require(e.get("technique") == s["technique"] and e.get("target") == s["target"], "target_drift")
            _develop(s, e)
        elif phase == "WAIT_CODE" and kind == "code":
            _code(s, e)
        elif phase == "PREFLIGHT" and kind == "launch":
            _launch(s, e)
        elif phase == "TRACK" and kind == "report":
            _report(s, e)
        elif phase in ("TRACK", "PREFLIGHT") and kind == "fault":
            _fault(s, e)
        else:
            raise ValueError("unexpected_event")
    s["revision"] = at + 1
    return s
