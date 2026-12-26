"""One isolated Loop v5 request. The caller pins the checkout and starts Python with -I."""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import importlib.util
import json
import math
import os
import re
import subprocess
import sys
from pathlib import Path
from types import ModuleType


class Hold(Exception):
    """Only static reason codes may cross the process boundary."""


def _require(condition: object, code: str) -> None:
    if not condition:
        raise Hold(code)


def _load(root: Path) -> ModuleType:
    # Load this worktree's script even if an unrelated 'scripts' package is installed.
    spec = importlib.util.spec_from_file_location("competition_loop", root / "scripts/competition_loop.py")
    if spec is None or spec.loader is None:
        raise Hold("missing_competition_loop")
    loop = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(loop)
    _require(loop.ROOT == root, "wrong_checkout")
    return loop


def _selection(req: dict, available: list[str]) -> list[str]:
    ids = req["ids"]
    _require(isinstance(ids, list) and ids and all(type(i) is str and i and "," not in i for i in ids),
             "bad_ids")
    chosen = set(ids)
    _require(len(chosen) == len(ids) and ids == [key for key in available if key in chosen], "bad_ids")
    return ids


def _identity(req: dict) -> None:
    _require(re.fullmatch("[a-f0-9]{40}", req["commit"]) and
             all(re.fullmatch("[a-f0-9]{64}", req[key]) for key in ("configuration", "tasks")),
             "bad_identity")
    _require(type(req["budget"]) in (float, int) and math.isfinite(req["budget"]) and req["budget"] > 0,
             "bad_budget")
    _require(isinstance(req["profile"], str) and req["profile"], "bad_profile")


def _experiment(loop: ModuleType, req: dict) -> dict:
    plan = json.loads(loop.PLAN.read_bytes())
    available, choices = loop.validate(plan, sys.maxsize)
    source = loop.ROOT / "bench/data" / plan["source"]
    result = {k: plan[k] for k in ("direction", "suite", "variable", "arms")}
    result.update(ids=available, choices=choices, tasks=hashlib.sha256(source.read_bytes()).hexdigest())
    if "profile" in req:
        _require(isinstance(req["profile"], str) and req["profile"], "bad_profile")
        result["configuration"] = loop._profile(req["profile"])
    if req["op"] == "plan":
        return result

    _identity(req)
    _require(type(req["cycle"]) is int and req["cycle"] >= 1, "bad_cycle")
    _require(all(result[key] == req[key] for key in ("direction", "tasks", "configuration")), "plan_drift")
    ids = _selection(req, available)

    def check() -> None:
        _require(loop._git("rev-parse", "HEAD") == req["commit"] and
                 loop._profile(req["profile"]) == req["configuration"] and
                 hashlib.sha256(source.read_bytes()).hexdigest() == req["tasks"], "identity_drift")

    def quiet_invoke(*args: str) -> int:
        # Keep cycle's own command, ordering, environment and checks. Native child
        # processes inherit OS handles, not Python's redirect_stdout (notably on Windows).
        check()
        env = dict(os.environ, PYTHONPATH=str(loop.ROOT / "src"), PYTHONUTF8="1")
        return subprocess.run([sys.executable, "-m", *args], cwd=loop.ROOT, env=env, stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode

    check()
    loop._invoke = quiet_invoke
    args = argparse.Namespace(profile=req["profile"], cycle=req["cycle"], budget_per_arm=req["budget"])
    _require(loop.cycle(plan, ids, choices, args) == 0, "cycle_failed")
    check()
    return {"ok": True}


def _registry(loop: ModuleType, direction: str) -> dict:
    from ases.bench import loop_audit as audit
    from ases.bench.schema import read_tasks

    # Only the frozen audit checkout defines registered experiments.
    _require(direction in loop.ARMS, "unknown_direction")
    suite, variable, arms = loop.ARMS[direction]
    kind, fixed = loop.EXPERIMENTS[direction]
    source = loop.ROOT / "bench/data" / audit.SUITES[suite]
    return dict(direction=direction, suite=suite, variable=variable, arms=arms,
                ids=[t.id for t in read_tasks(source) if t.type == kind],
                tasks=hashlib.sha256(source.read_bytes()).hexdigest(),
                choices=[f"{fixed},{variable}={name}" for name in arms])


def _audit(loop: ModuleType, req: dict) -> dict:
    from ases.bench import loop_audit as audit

    _identity(req)
    direction = req["direction"]
    expected = _registry(loop, direction)
    folder = Path(req["folder"]).resolve()
    match = re.fullmatch(r"round-([1-9][0-9]*)", folder.name)
    _require(match and folder.parts[-5:-1] == ("runs", "competition", direction, req["commit"]),
             "wrong_round")
    if "cycle" in req:
        _require(type(req["cycle"]) is int and req["cycle"] == int(match[1]), "wrong_round")

    # Use 08's registry, never paths or switches supplied by the experiment archive.
    suite, variable, arms = loop.ARMS[direction]
    _require(expected["tasks"] == req["tasks"], "suite_drift")
    ids = _selection(req, expected["ids"])
    manifest = json.loads((folder / "plan.json").read_bytes())
    expected.update({k: req[k] for k in ("commit", "ids", "budget", "configuration")})
    expected["profile"] = hashlib.sha256(req["profile"].encode()).hexdigest()
    _require(manifest == expected and type(manifest["budget"]) in (float, int), "manifest_drift")

    settings = {}
    for name, flags in zip(arms, expected["choices"], strict=True):
        arm = folder / name
        _require(arm.resolve().parent == folder, "wrong_arm")
        cfg = settings[name] = audit._settings(arm)
        _require(cfg["git_commit"] == req["commit"] and cfg["budget"] == req["budget"] and
                 cfg["model_profile"] == req["profile"] and cfg["reps"] == cfg["concurrency"] == 1 and
                 cfg["small_window"] == 200000 and cfg["big_window"] == 1000000, "settings_drift")
        selection = cfg["techniques"]
        planned = dict(item.split("=", 1) for item in flags.split(","))
        _require(selection.get(variable, "auto") == name and
                 {k: v for k, v in selection.items() if v != "auto"} ==
                 {k: v for k, v in planned.items() if v != "auto"}, "switch_drift")
    base = arms[0]
    _require([t.id for t in audit._plan(settings[base], suite)] == ids, "selection_drift")
    pairs = {f"C-{i}-r0": i for i in ids}
    left, old, _, _ = audit._read(folder / base, settings[base], pairs)
    failed = {row.task_id for row in left.values() if not row.success}
    comparisons = {}
    for name in arms[1:]:
        report = audit.audit(folder / base, folder / name, suite, variable)
        rows, counts, _, _ = audit._read(folder / name, settings[name], pairs)
        failed.update(row.task_id for row in rows.values() if not row.success)
        # Never transfer one task's observed activation to a gain on a different task.
        active = [i for key, i in pairs.items()
                  if audit.exposure(variable, {key: rows[key]}, left, counts)["active"]]
        _require(len(active) == report["exposure"]["candidate"]["active"], "activity_drift")
        deltas = [{k: counts[key][k] - old[key][k] for k in
                   ("tokens", "calls", "expert_calls", "seconds", "usd")} for key in pairs]
        comparisons[name] = dict(report, active_ids=active, task_deltas=deltas)
    return dict(direction=direction, baseline=base, comparisons=comparisons, failed_ids=[i for i in ids if i in failed])


def main() -> int:
    sys.dont_write_bytecode = True
    root = Path.cwd().resolve()
    sys.path[:0] = [str(root / "src"), str(root)]
    status = 2
    reason = "bad_request"
    with open(os.devnull, "w", encoding="utf-8") as quiet, contextlib.redirect_stdout(quiet), \
            contextlib.redirect_stderr(quiet):
        try:
            req = json.loads(sys.stdin.buffer.read())
            op = req["op"]
            _require(op in ("plan", "run", "registry", "audit"), "bad_operation")
            reason = op + "_failed"
            loop = _load(root)
            if op == "registry":
                result = _registry(loop, req["direction"])
            elif op == "audit":
                result = _audit(loop, req)
            else:
                result = _experiment(loop, req)
            response = json.dumps(result, allow_nan=False)
            status = 0
        except Hold as exc:
            response = json.dumps({"error": str(exc)})
        except (Exception, SystemExit):
            # Exceptions from worktrees or archives may include raw answers or credentials.
            response = json.dumps({"error": reason})
    sys.stdout.buffer.write(response.encode("ascii") + b"\n")
    return status


if __name__ == "__main__":
    raise SystemExit(main())
