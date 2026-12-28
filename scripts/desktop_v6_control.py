"""One durable, serialized V6 pilot per control checkout, separate from lane development."""
from __future__ import annotations

from decimal import Decimal
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys

from ases.models import LOCAL_MODELS
from ases.platform import atomic_write_text
from . import desktop_v5_board as tickets
from . import desktop_v5_trees as trees
from .desktop_v5_screen import require
from .desktop_v6_audit import BASE
from .desktop_v6_report import ARMS, STAGES, decide, report

ROOT = Path(__file__).resolve().parents[1]
STORE = ROOT / "runs/desktop-loop/v6"
WORKER = Path(__file__).with_name("desktop_v6_worker.py").resolve()


def save(state: dict) -> None:
    atomic_write_text(STORE / "board.json", tickets.encode(state) + "\n", mode=0o600)
    atomic_write_text(STORE / "report.md", report(state), mode=0o600)


def load() -> dict:
    path = STORE / "board.json"
    require(path.is_file() and not path.is_symlink(), "prepare_required")
    state = json.loads(path.read_bytes())
    require(state["version"] == 6 and state["base"] == BASE, "wrong_version")
    return state


def summary(state: dict) -> dict:
    auth = state["auth"]
    limits = None if not auth else dict(answers=auth["answers"], usd=auth["usd"], per_arm=auth["per_arm"],
                                       effective_arm_usd=min(auth["per_arm"], auth["identity"]["task_usd"]),
                                       calls_per_arm=auth["identity"]["max_calls"],
                                       reserved_usd=str(Decimal(str(auth["per_arm"])) * state["reserved"]))
    return dict(version=6, control=state["control"], base=BASE, state=state["state"], active=state["active"],
                failure=state.get("failure"),
                reserved=state["reserved"], limits=limits, plans=state["plans"], arms=state["arms"],
                decisions=state["decisions"], heads=state["heads"], changes_left=state["changes"] - len(state["tickets"]),
                dispatched=state["dispatched"], pending=tickets.summary({**state, "auth": None})["pending"])


def _clean(path: Path) -> None:
    require(not trees._git(path, "status", "--porcelain", "--untracked-files=normal", "--ignore-submodules=none"),
            "dirty_worktree")


def _baseline(state: dict) -> Path:
    common, head, _ = trees._identity(ROOT)
    solver = Path(state["root"]) / "solver"
    require(head == state["control"] and solver.resolve() == solver and
            trees._identity(solver) == (common, BASE, "HEAD"), "revision_drift")
    _clean(ROOT)
    _clean(solver)
    return solver


def prepare(root: Path, changes: int) -> dict:
    root = root.resolve()
    require(not root.is_relative_to(ROOT) and not ROOT.is_relative_to(root), "use_separate_directory")
    require(0 <= changes <= 8, "bad_change_cap")
    if (STORE / "board.json").exists():
        state = load()
        require(state["root"] == str(root) and state["changes"] == changes, "already_initialized")
        _baseline(state)
        return state
    _clean(ROOT)
    common, head, _ = trees._identity(ROOT)
    require(not root.is_relative_to(common), "use_separate_directory")
    solver = root / "solver"
    # Never attach a new campaign to an old V5 checkout, ledger or candidate.
    owner = root / "v6-owner.json"
    stamp = tickets.encode(dict(control=head, store=str(STORE)))
    root.mkdir(parents=True, exist_ok=True)
    if any(root.iterdir()):
        require(owner.is_file() and not owner.is_symlink() and owner.read_text("utf-8") == stamp, "used_root")
    else:
        with owner.open("x", encoding="utf-8") as f:
            f.write(stamp)
    if not solver.exists():
        trees._git(ROOT, "worktree", "add", "--quiet", "--detach", str(solver), BASE)
    heads = trees.prepare(ROOT, root)
    require(all(trees._git(ROOT, "rev-parse", f"refs/remotes/origin/competition/{d}") == sha
                for d, sha in heads.items()), "lane_drift")
    auditor = trees.prepare_auditor(ROOT, root, heads[trees.DIRECTIONS[-1]])
    state = dict(version=6, control=head, root=str(root), base=BASE, heads=heads, auditor=auditor,
                 checked={}, changes=changes, tickets=[], cycles={}, auth=None, plans={}, arms={},
                 decisions={}, state="PREPARED", active=None, reserved=0, dispatched=[])
    _baseline(state)
    save(state)
    return state


def worker(state: dict, op: str, stage: str = "", **kwargs) -> dict:
    solver = _baseline(state)
    folder = STORE / stage
    require(folder.resolve() == folder, "redirected_stage")
    request = dict(op=op, stage=stage, folder=str(folder), **kwargs)
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    if env.get("ASES_MODELS_FILE"):
        env["ASES_MODELS_FILE"] = str(Path(env["ASES_MODELS_FILE"]).expanduser().resolve())
    elif (ROOT / LOCAL_MODELS).is_file():
        env["ASES_MODELS_FILE"] = str(ROOT / LOCAL_MODELS)
    reply = subprocess.run([sys.executable, "-I", "-B", str(WORKER)], cwd=solver, env=env,
                           input=tickets.encode(request).encode("ascii"),
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    require(reply.returncode == 0, "child_failed")
    result = json.loads(reply.stdout)
    if "error" in result:
        raise ValueError(result["error"])
    _baseline(state)
    return result["data"]


def plan(state: dict) -> None:
    require(state["state"] in ("PREPARED", "PLANNED"), "plan_frozen")
    for stage in STAGES:
        proposal = worker(state, "select", stage)
        require(proposal["stage"] == stage and (proposal["evidence_regions"] == 1 if stage == "guard"
                else proposal["evidence_regions"] >= 2), "bad_geometry")
        require(state["plans"].get(stage, proposal) == proposal, "plan_drift")
        state["plans"][stage] = proposal
        save(state)
    require(state["plans"]["probe"]["seed"] != state["plans"]["replicate"]["seed"], "duplicate_seed")
    state["state"] = "PLANNED"
    save(state)


def authorize(state: dict, profile: str, per_arm: float, usd: float, answers: int) -> None:
    require(state["state"] in ("PLANNED", "AUTHORIZED", "NEEDS_BUDGET"), "authorization_closed")
    require(re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", profile) and not profile.startswith("-")
            and answers in (2, 4, 6) and 0 < per_arm <= usd and math.isfinite(usd)
            and Decimal(str(per_arm)) * answers <= Decimal(str(usd)), "invalid_limits")
    identity = worker(state, "profile", auth=dict(profile=profile))
    require(identity["max_calls"] > 0 and identity["task_usd"] > 0, "invalid_task_caps")
    auth = dict(profile=profile, per_arm=per_arm, usd=usd, answers=answers, identity=identity)
    previous = state["auth"]
    if previous:
        require(all(previous[k] == auth[k] for k in ("profile", "per_arm", "identity"))
                and previous["usd"] <= usd and previous["answers"] <= answers, "authorization_drift")
    state.update(auth=auth, state="AUTHORIZED")
    save(state)


def _digest(stage: str, group: str, row_id: str) -> str:
    root = STORE / stage / group
    paths = ("ledger.jsonl.attempts/" + sha256(row_id.encode()).hexdigest(), "exp.json",
             "results.jsonl", "ledger.jsonl", "delivery.json", f"handoffs/{row_id}.jsonl")
    result = sha256()
    for name in paths:
        path = root / name
        require(path.resolve() == path, "redirected_artifact")
        result.update(sha256(path.read_bytes()).digest())
    return result.hexdigest()


def _integrity(state: dict) -> None:
    require(set(state["plans"]) == set(STAGES), "missing_stage")
    for stage, p in state["plans"].items():
        tasks = STORE / stage / "tasks.jsonl"
        require(tasks.resolve() == tasks and sha256(tasks.read_bytes()).hexdigest() == p["tasks_sha256"],
                "task_drift")
        arms = state["arms"].get(stage, {})
        for g, arm in arms.items():
            require(_digest(stage, g, f"{g}-{p['task_id']}-r0") == arm["digest"], "artifact_drift")
        if stage in state["decisions"]:
            require(set(arms) == set(ARMS) and decide(stage, arms) == state["decisions"][stage],
                    "decision_drift")
        else:
            require("C" not in arms, "missing_decision")


def reconcile(state: dict) -> None:
    """Consume the original dispatch only. A terminal error is never a scored arm."""
    require(state["active"] is not None, "nothing_pending")
    stage, group = state["active"]
    _integrity(state)
    plan = state["plans"][stage]
    row_id = f"{group}-{plan['task_id']}-r0"
    digest = _digest(stage, group, row_id)
    arm = worker(state, "audit", stage, group=group, plan=plan, auth=state["auth"])
    require(digest == _digest(stage, group, row_id), "artifact_drift")
    arm["digest"] = digest
    if "failure" in arm["metrics"]:
        require(arm["metrics"]["failure"]["code"] == "reply_truncated"
                and arm["metrics"]["success"] is None and "funnel" not in arm, "invalid_failure")
        state.update(active=None, state="RUNTIME_ERROR", failure=dict(stage=stage, group=group, **arm))
        save(state)
        return
    data = state["arms"][stage]
    data[group] = arm
    state.update(active=None, state="AUTHORIZED")
    if group == "C":
        decision = decide(stage, data)
        state["decisions"][stage] = decision
        if decision["verdict"] != "EXPAND":
            state["state"] = decision["verdict"]
    save(state)


def run(state: dict) -> None:
    require(state["active"] is None, "reconcile_required")
    require(state["state"] == "AUTHORIZED", "not_authorized_or_finished")
    auth = state["auth"]
    for stage in STAGES:
        if stage in state["decisions"]:
            require(state["decisions"][stage]["verdict"] == "EXPAND", "expansion_denied")
            continue
        _integrity(state)
        require(worker(state, "profile", auth=auth) == auth["identity"], "settings_drift")
        if stage not in state["arms"]:
            count = state["reserved"] + 2
            if count > auth["answers"] or Decimal(str(auth["per_arm"])) * count > Decimal(str(auth["usd"])):
                state.update(state="NEEDS_BUDGET")
                save(state)
                return
            require(not any((STORE / stage / g).exists() for g in ARMS), "existing_attempt")
            state["reserved"] = count
            state["arms"][stage] = {}
        for group in ARMS:
            if group in state["arms"][stage]:
                continue
            _integrity(state)
            marker = [stage, group]
            require(marker not in state["dispatched"] and not (STORE / stage / group).exists(), "existing_attempt")
            state["dispatched"].append(marker)
            state.update(active=marker, state="PENDING_AUDIT")
            save(state)
            worker(state, "dispatch", stage, group=group, plan=state["plans"][stage], auth=auth)
            reconcile(state)
            if state["state"] != "AUTHORIZED":
                return
