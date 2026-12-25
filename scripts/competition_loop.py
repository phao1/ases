"""One diagnostic cycle for this checkout. Default action is a read-only plan."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PLAN = ROOT / "docs/competition/loop.json"


def validate(plan: dict, limit: int) -> tuple[list[str], list[str]]:
    """Resolve the real switches before any arm starts."""
    from ases.bench.runners import run_techniques
    from ases.bench.schema import read_tasks
    from ases.core.techniques import Techniques

    source = ROOT / "bench/data" / plan["source"]
    tasks = [t for t in read_tasks(source) if t.type == plan["type"]][:limit]
    if not tasks or limit < 1:
        raise ValueError("empty selection")
    choices = [plan["fixed"] + "," + plan["variable"] + "=" + value for value in plan["arms"]]
    arms = [Techniques.from_flags([flag]) for flag in choices]
    for task in tasks:
        resolved = [run_techniques(arm, "C", task).to_dict() for arm in arms]
        values = [r.pop(plan["variable"], "auto") for r in resolved]
        if (len(set(values)) < 2 or values != plan["arms"]
                or any(r != resolved[0] for r in resolved[1:])):
            raise ValueError("expected exactly one effective variable")
    return [t.id for t in tasks], choices


def _invoke(*args: str) -> int:
    env = dict(os.environ, PYTHONPATH=str(ROOT / "src"), PYTHONUTF8="1")
    return subprocess.run([sys.executable, "-m", *args], cwd=ROOT, env=env).returncode


def _git(*args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=ROOT, encoding="utf-8").strip()


def _profile(name: str) -> str:
    from ases.models import select_profile

    model = select_profile(name=name)
    model.check_window("C", 200000)
    if model.pricing_unknown:
        raise ValueError("profile has no pricing. Set its rates, or free=true for a genuinely free service")
    # The manifest must not contain headers, credentials or profile contents.
    keys = ("name", "model", "context_window", "base_url", "free", "price_input", "price_output",
            "price_cache_hit", "min_output", "max_output", "token_param", "extra_body", "drop_params")
    spec = json.dumps({k: getattr(model, k) for k in keys}, sort_keys=True)
    return hashlib.sha256(spec.encode()).hexdigest()


def cycle(plan: dict, ids: list[str], choices: list[str], args: argparse.Namespace) -> int:
    if not args.profile or args.cycle is None or args.cycle < 1 or not (
            args.budget_per_arm and math.isfinite(args.budget_per_arm) and args.budget_per_arm > 0):
        raise ValueError("run requires --profile, --cycle and a positive --budget-per-arm")
    if _git("status", "--porcelain", "--", "src", "scripts/competition_loop.py", "docs/competition",
            "bench/data/" + plan["source"]):
        raise ValueError("commit or set aside changes to the experiment before running")
    fingerprint = _profile(args.profile)
    commit = _git("rev-parse", "HEAD")
    folder = ROOT / "runs/competition" / plan["direction"] / commit / f"round-{args.cycle}"
    folder.mkdir(parents=True, exist_ok=True)
    tasks = ROOT / "bench/data" / plan["source"]
    identity = {"direction": plan["direction"], "variable": plan["variable"], "suite": plan["suite"],
                "arms": plan["arms"], "commit": commit, "choices": choices, "ids": ids, "budget": args.budget_per_arm,
                "tasks": hashlib.sha256(tasks.read_bytes()).hexdigest(),
                "profile": hashlib.sha256(args.profile.encode()).hexdigest(), "configuration": fingerprint}
    manifest = folder / "plan.json"
    try:
        with manifest.open("x", encoding="utf-8") as f:
            json.dump(identity, f, sort_keys=True, indent=2)
    except FileExistsError:
        if json.loads(manifest.read_bytes()) != identity:
            raise ValueError("cycle configuration changed, use a new cycle")
    if plan["suite"] == "nav2m":
        embedded = folder / "tasks.jsonl"
        if _invoke("ases", "gen-embed", "--tasks", str(tasks), "--tokens", "2000000", "--seed", "7",
                   "--out", str(embedded), "--work", str(folder / "work")):
            return 1
        tasks = embedded
    for arm, choice in zip(plan["arms"], choices, strict=True):
        if (_profile(args.profile) != fingerprint or _git("rev-parse", "HEAD") != commit or
                _git("status", "--porcelain", "--", "src", "scripts/competition_loop.py", "docs/competition",
                     "bench/data/" + plan["source"])):
            raise ValueError("profile or worktree changed during cycle")
        out = folder / arm
        if _invoke("ases", "run", "--tasks", str(tasks), "--groups", "C", "--only-ids", ",".join(ids),
                   "--tech", choice, "--exp", str(out), "--small-window", "200000", "--big-window", "1000000",
                   "--reps", "1", "--concurrency", "1", "--model-profile", args.profile,
                   "--budget", str(args.budget_per_arm)):
            return 1
        from ases.bench.report import latest_results
        from ases.bench.schema import read_results

        rows = latest_results(read_results(out / "results.jsonl"))
        if set(rows) != {f"C-{key}-r0" for key in ids} or any(
                type(r.success) is not bool or r.error and (r.success or not (
                    r.error == "step limit" or r.error.startswith("8 consecutive unusable model replies.")))
                or r.rejected_calls or r.meta.get("unmetered_calls") != 0 or r.meta.get("estimated_usage_calls")
                or not 0 < r.meta.get("max_delivered_tokens", 0) <= 200000
                or r.meta.get("git_commit") != commit
                or r.meta.get("techniques", {}).get(plan["variable"], "auto") != arm for r in rows.values()):
            raise ValueError("incomplete or invalid arm, inspect results before resuming")
        if plan["type"] != "T3" and _invoke("ases", "fidelity", "--exp", str(out)):
            return 1
    print(folder)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("plan", "check", "run"), nargs="?", default="plan")
    parser.add_argument("--limit", type=int, default=3)
    parser.add_argument("--cycle", type=int)
    parser.add_argument("--budget-per-arm", type=float)
    parser.add_argument("--profile")
    args = parser.parse_args(argv)
    sys.path.insert(0, str(ROOT / "src"))
    plan = json.loads(PLAN.read_bytes())
    ids, choices = validate(plan, args.limit)
    print(json.dumps({**plan, "selected": len(ids), "answers": len(ids) * len(choices)}, indent=2), flush=True)
    if args.action == "check":
        tests = ["tests/test_competition_loop.py", "tests/" + plan["test"]]
        if "boundary" in plan:
            tests.append("tests/" + plan["boundary"])
        if "scout" in plan:
            tests.append("tests/test_eval_agent.py::" + plan["scout"])
        return _invoke("pytest", *tests)
    if args.action == "run":
        return cycle(plan, ids, choices, args)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, subprocess.CalledProcessError, ValueError) as exc:
        sys.exit(f"HOLD: {exc}")
