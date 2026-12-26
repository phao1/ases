"""Run one registered comparison in its own checkout, then audit it independently."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import sys

from .desktop_v5_trees import DIRECTIONS, revision

AUDITOR = DIRECTIONS[-1]
WORKER = Path(__file__).with_name("desktop_v5_worker.py").resolve()


def require(ok: object, reason: str) -> None:
    if not ok:
        raise ValueError(reason)


def worker(tree: Path, op: str, **kwargs) -> dict:
    reply = subprocess.run([sys.executable, "-I", str(WORKER)], cwd=tree,
                           input=json.dumps(dict(kwargs, op=op), allow_nan=False).encode("ascii"),
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    result = json.loads(reply.stdout)
    if reply.returncode:
        reason = result.get("error")
        raise ValueError(reason if isinstance(reason, str) and re.fullmatch("[a-z_]{1,50}", reason)
                         else "worker_failed")
    return result


def check(root: Path, name: str, sha: str) -> None:
    tree = root / name
    require(revision(root, name) == sha, "head_drift")
    result = subprocess.run([sys.executable, "-m", "scripts.competition_loop", "check"], cwd=tree,
                            env=dict(os.environ, PYTHONPATH=str(tree / "src"), PYTHONUTF8="1"),
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    require(result.returncode == 0 and revision(root, name) == sha, "checks_failed")


def registered(root: Path, name: str, sha: str, auditor: str, profile: str | None) -> dict:
    require(revision(root, name) == sha, "head_drift")
    require(revision(root / ".audit", AUDITOR) == auditor, "auditor_drift")
    plan = worker(root / name, "plan", **({"profile": profile} if profile else {}))
    fixed = worker(root / ".audit" / AUDITOR, "registry", direction=name)
    require(all(fixed[k] == plan[k] for k in ("direction", "suite", "variable", "arms",
                                             "choices", "tasks", "ids")), "registry_drift")
    return plan


def select(plan: dict, limit: int | None, ids: str | None, prior: dict | None, guard: bool) -> list[str]:
    """Only audited failures may drive an automatic retry. Never silently pad the selection."""
    available = plan["ids"]
    require(limit is None or limit > 0, "bad_limit")
    require(not guard or prior is not None, "guard_requires_history")
    if prior is not None:
        require(prior["state"] == "AUDITED", "no_audited_source")
        for k in ("direction", "tasks", "variable", "suite", "arms", "configuration"):
            require(plan.get(k) == prior.get(k), "history_drift")
        failed = prior["result"]["failed_ids"]
        require(failed == [i for i in prior["ids"] if i in failed], "invalid_history")
        selected = failed[:limit]
        if selected and guard:
            passed = [i for i in prior["ids"] if i not in failed]
            require(passed, "no_passing_guard")
            selected = selected + passed[:1]
    elif ids is not None:
        require(limit is None, "ids_with_limit")
        selected = ids.split(",")
    else:
        selected = available[:limit or 1]
    chosen = set(selected)
    ordered = [i for i in available if i in chosen]
    require(len(ordered) == len(selected), "invalid_selection")
    return ordered


def folder(root: Path, job: dict) -> Path:
    name = job["direction"]
    return root / name / "runs" / "competition" / name / job["commit"] / f"round-{job['cycle']}"


def classify(ids: list[str], arm: dict) -> dict:
    """Flag gains only on the same task as activation. Never promote from a screen."""
    active = set(arm["active_ids"])
    gains = [r["ordinal"] for r in arm["review"] if r["candidate"] > r["base"]]
    linked = [n for n in gains if ids[n - 1] in active]
    cells = arm["cells"]
    if cells["loss"]:
        verdict = "REGRESSION"
    elif linked:
        verdict = "SIGNAL"
    elif not active:
        verdict = "NO_SIGNAL"
    else:
        verdict = "INCONCLUSIVE"
    return dict(arm, signal=verdict, linked_gain_ordinals=linked)


def execute(root: Path, job: dict, auth: dict, auditor: str, *, audit_only: bool) -> dict:
    name = job["direction"]
    request = {k: job[k] for k in ("direction", "tasks", "configuration", "ids", "commit", "cycle")}
    request.update(profile=auth["profile"], budget=auth["per_arm"])
    path = folder(root, job)
    require(path.resolve() == path, "wrong_round")
    if not audit_only:
        plan = registered(root, name, job["commit"], auditor, auth["profile"])
        require(all(plan[k] == job[k] for k in ("tasks", "configuration", "arms", "variable", "suite")),
                "plan_drift")
        require(not path.exists(), "round_exists")
        require(worker(root / name, "run", **request).get("ok") is True, "cycle_failed")
        require(revision(root, name) == job["commit"], "head_drift")
    audit = root / ".audit"
    require(revision(audit, AUDITOR) == auditor, "auditor_drift")
    data = worker(audit / AUDITOR, "audit", folder=str(path), **request)
    require(revision(audit, AUDITOR) == auditor, "auditor_drift")
    require(data["direction"] == name and data["baseline"] == job["arms"][0] and
            set(data["comparisons"]) == set(job["arms"][1:]), "audit_drift")
    data["comparisons"] = {k: classify(job["ids"], arm) for k, arm in data["comparisons"].items()}
    return data
