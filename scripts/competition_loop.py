"""Read an existing diagnostic cycle, without contacting any model or changing its files."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ARMS = {
    "01-address": ("cross", "recall", ["auto", "cited"]),
    "02-partition": ("shop", "split", ["static", "directory", "random"]),
    "03-navigation": ("nav2m", "global_view", ["on", "query"]),
    "04-protocol": ("cross", "handoff", ["prefix", "evidence"]),
    "05-consistency": ("edits", "consistency", ["observe", "fresh"]),
    "06-merge": ("cross", "merge", ["off", "item"]),
    "07-consult": ("cross", "consult_rounds", ["3", "2", "1"]),
}


# Independent copy of the registered experiments. Never execute flags or
# read a dataset path from an untrusted run archive.
EXPERIMENTS = {
    "01-address": ("T8", "protocol=v2,index=knowledge"),
    "02-partition": ("T6", "protocol=v2,index=code,global_view=off,sweep=on,consult=off,recursive=off,resolve=off,verify=on"),
    "03-navigation": ("T2", "protocol=v2,index=knowledge,split=static"),
    "04-protocol": ("T7", "protocol=v2,index=knowledge"),
    "05-consistency": ("T3", "protocol=v2,index=knowledge"),
    "06-merge": ("T7", "protocol=v2,index=knowledge,verify=on,resolve=off"),
    "07-consult": ("T8", "protocol=v2,index=knowledge,consult=on"),
}


def inspect_cycle(folder: Path) -> dict:
    from ases import config
    from ases.bench.loop_audit import Hold, SUITES, audit, _plan, _settings
    from ases.bench.schema import read_tasks

    manifest = json.loads((folder / "plan.json").read_bytes())
    direction = manifest["direction"]
    if direction not in ARMS:
        raise Hold("unknown_direction")
    suite, variable, arms = ARMS[direction]
    if (suite, variable, arms) != (manifest["suite"], manifest["variable"], manifest["arms"]):
        raise Hold("plan_drift")
    first = _settings(folder / arms[0])
    ids = [t.id for t in _plan(first, suite)]
    kind, fixed = EXPERIMENTS[direction]
    choices = [f"{fixed},{variable}={name}" for name in arms]
    source = config.REPO_ROOT / "bench/data" / SUITES[suite]
    expected = [task.id for task in read_tasks(source) if task.type == kind][:len(ids)]
    if (manifest.get("choices") != choices or manifest.get("tasks") != hashlib.sha256(source.read_bytes()).hexdigest()
            or manifest.get("profile") != hashlib.sha256(first["model_profile"].encode()).hexdigest()
            or not first["budget"] > 0 or first["concurrency"] != 1 or expected != ids):
        raise Hold("unregistered_cycle")
    if (first["git_commit"] != manifest["commit"] or not re.fullmatch("[0-9a-f]{40}", manifest["commit"])
            or first["budget"] != manifest["budget"] or ids != manifest["ids"] or first["reps"] != 1
            or first["small_window"] != 200000 or first["big_window"] != 1000000):
        raise Hold("cycle_drift")
    for name, flags in zip(arms, choices, strict=True):
        selection = _settings(folder / name)["techniques"]
        if selection.get(variable, "auto") != name:
            raise Hold("mislabelled_arm")
        planned = dict(part.split("=", 1) for part in flags.split(","))
        if ({k: v for k, v in selection.items() if v != "auto"}
                != {k: v for k, v in planned.items() if v != "auto"}):
            raise Hold("fixed_switch_drift")
    comparisons = {name: audit(folder / arms[0], folder / name, suite, variable) for name in arms[1:]}
    return {"direction": direction, "baseline": arms[0], "comparisons": comparisons}


def inspect_all(parent: Path, cycle: int) -> dict:
    """Read one round from sibling worktrees, without picking a 'best' commit."""
    from ases.bench.loop_audit import Hold

    reports = {}
    for direction in ARMS:
        matches = list(parent.glob(f"*/runs/competition/{direction}/*/round-{cycle}"))
        if not matches:
            reports[direction] = {"status": "not_run"}
            continue
        try:
            if len(matches) != 1:
                raise Hold("multiple_commits_or_worktrees")
            report = inspect_cycle(matches[0])
            if report["direction"] != direction:
                raise Hold("wrong_direction")
            reports[direction] = report
        except Hold as exc:
            reports[direction] = {"status": "hold", "reason": str(exc)}
        except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError, OverflowError):
            reports[direction] = {"status": "hold", "reason": "malformed_archive"}
    return reports


def main(argv: list[str] | None = None) -> int:
    sys.path.insert(0, str(ROOT / "src"))
    from ases.bench.loop_audit import Hold

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("plan", "check", "audit", "audit-all"), nargs="?", default="plan")
    parser.add_argument("folder", type=Path, nargs="?")
    parser.add_argument("--cycle", type=int)
    args = parser.parse_args(argv)
    if args.action == "audit-all":
        if args.folder is None or not args.folder.is_dir() or not args.cycle or args.cycle < 1:
            parser.error("audit-all requires the parent of the worktrees and a positive --cycle")
        reports = inspect_all(args.folder, args.cycle)
        print(json.dumps(reports, indent=2, allow_nan=False, sort_keys=True))
        return 2 if any("status" in report for report in reports.values()) else 0
    if args.action == "check":
        return subprocess.run([sys.executable, "-m", "pytest", "tests/test_loop_audit.py",
                               "tests/test_loop_audit_boundary.py"],
                              cwd=ROOT, env=dict(os.environ, PYTHONPATH=str(ROOT / "src"))).returncode
    if args.action == "audit":
        if args.folder is None:
            parser.error("audit requires the round directory")
        try:
            report = inspect_cycle(args.folder)
            print(json.dumps(report, indent=2, allow_nan=False, sort_keys=True))
        except Hold as exc:
            print(f"HOLD: {exc}", file=sys.stderr)
            return 2
        except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError, OverflowError):
            print("HOLD: unreadable or malformed archive", file=sys.stderr)
            return 2
    else:
        print(json.dumps(ARMS, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
