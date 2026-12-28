"""A single isolated operation. Load ases from the pinned solver, never from the control tree."""
from __future__ import annotations

import argparse
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import asdict
from hashlib import sha256
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

if __name__ == "__main__":
    sys.path[:0] = [str(Path.cwd() / "src"), str(Path(__file__).resolve().parents[1])]

from ases import config
from ases.bench import cli_run
from ases.bench.schema import read_tasks
from ases.bench.synth.tasks import prepare_workdir
from ases.models import ModelProfile, select_profile
from ases.platform import atomic_write_text
from scripts.desktop_v6_audit import BASE, FLAGS, Hold, audit_arm
from scripts.desktop_v6_delivery import capture
from scripts.desktop_v6_funnel import funnel
from scripts.desktop_v6_select import select


def fingerprint(profile: ModelProfile) -> dict:
    for group in ("C1", "C"):
        profile.check_window(group, 200_000)
    if profile.pricing_unknown:
        raise Hold("pricing_unknown")
    calls, cost = config.Budget().c_task_caps(0)
    # Compare settings without resolving header/key references or emitting endpoints.
    config_bytes = json.dumps(asdict(profile), default=str, sort_keys=True, allow_nan=False).encode()
    return dict(digest=sha256(config_bytes).hexdigest(), max_calls=calls, task_usd=cost)


def _inputs(folder: Path, plan: dict) -> Path:
    path = folder / "tasks.jsonl"
    if (folder.is_symlink() or path.is_symlink() or sha256(path.read_bytes()).hexdigest() != plan["tasks_sha256"]):
        raise Hold("task_drift")
    task, = read_tasks(path)
    if (task.type != plan["kind"] or task.type not in ("T2", "T6") or task.id != plan["task_id"]
            or task.repo_seed != plan["seed"] or task.repo_tokens != 900_000 or task.repo or task.embedding
            or task.tools_mode != "readonly" or task.hidden_tests):
        raise Hold("unexpected_task")
    return path


def _run(folder: Path, plan: dict, group: str, auth: dict) -> None:
    target = folder / group
    tasks = _inputs(folder, plan)
    parser = argparse.ArgumentParser()
    cli_run.register(parser.add_subparsers())
    args = parser.parse_args([
        "run", "--tasks", str(tasks), "--exp", str(target), "--groups", group,
        "--only-ids", plan["task_id"], "--budget", str(auth["per_arm"]),
        "--concurrency", "1", "--reps", "1", "--small-window", "200000", "--big-window", "1000000",
        "--model-profile", auth["profile"], "--tech", FLAGS,
    ])
    # Reserve the maximum charge before dispatch, including expert subcalls.
    factory = cli_run.make_server
    run_id = f"{group}-{plan['task_id']}-r0"

    def server(port, key, ledger, budget, **options):
        if fingerprint(options["profile"]) != auth["identity"]:
            raise Hold("settings_drift")
        cap = min(budget, auth["identity"]["task_usd"])
        return factory(port, key, ledger, cap, job_windows={run_id: 200_000}, **options)

    # No runner resume, prior attempt or results from a different cycle.
    target.mkdir()
    # Both arms are read-only core QA. No kernel discovery or Docker is needed.
    with (capture() as prompts, patch.object(cli_run, "make_server", server),
          patch.object(cli_run, "resolve_kernel", lambda *_: None)):
        if args.handler(args) != 0:
            raise Hold("runner_failure")
    record = dict(run_id=run_id, base=BASE, profile=auth["identity"]["digest"],
                  tasks_sha256=plan["tasks_sha256"], prompts=prompts)
    atomic_write_text(target / "delivery.json", json.dumps(record, allow_nan=False) + "\n", mode=0o600)


def _audit(folder: Path, plan: dict, group: str, auth: dict, model: str, *, inspect: bool = False) -> dict:
    tasks = _inputs(folder, plan)
    path = folder / group
    args = (auth["profile"], auth["per_arm"], model)
    row, events, metrics = audit_arm(path, plan, group, *args, inspect=inspect)
    receipt = path / "delivery.json"
    record = json.loads(receipt.read_bytes())
    prompts = record["prompts"]
    failure = metrics.get("failure")
    turns = failure["delivered_turns"] if failure else row.meta["steps"]
    if (receipt.is_symlink() or record["run_id"] != row.run_id or record["base"] != BASE
            or record["profile"] != auth["identity"]["digest"] or record["tasks_sha256"] != plan["tasks_sha256"]
            or not isinstance(prompts, list) or len(prompts) != turns
            or any(type(r["step"]) is not int or r["step"] != i or not isinstance(r["entries"], list)
                   for i, r in enumerate(prompts))):
        raise Hold("bad_delivery_log")
    if failure:
        return dict(metrics=metrics)
    solo = None
    if group == "C":
        solo, _, control = audit_arm(folder / "C1", plan, "C1", *args)
        if "failure" in control:
            raise Hold("failed_control")
    task, = read_tasks(tasks)
    with TemporaryDirectory(dir=folder) as work:
        repo = prepare_workdir(task, Path(work) / "src")
        counts = funnel(task, repo, events, row, prompts, solo=solo)
    if counts["expert_calls"] != metrics["expert_calls"] or counts["truth_items"] != plan["evidence_items"]:
        raise Hold("funnel_mismatch")
    metrics["step_limit"] = row.error == "step limit"
    return dict(metrics=metrics, funnel=counts)


def inspect_failure(archive: Path) -> dict:
    """Read a pending R6 failure in place. Never open the controller or resolve a model profile."""
    from scripts.desktop_v6_report import ARMS, STAGES

    archive = archive.resolve()
    state = json.loads((archive / "board.json").read_bytes())
    if (state["version"] != 6 or state["base"] != BASE or state["state"] != "PENDING_AUDIT"
            or not state["active"] or state["dispatched"].count(state["active"]) != 1):
        raise Hold("no_pending_archive")
    stage, group = state["active"]
    if stage not in STAGES or group not in ARMS or group in state["arms"][stage] or stage in state["decisions"]:
        raise Hold("unexpected_archive")
    folder = archive / stage
    model = json.loads((folder / group / "exp.json").read_bytes())["model"]
    result = _audit(folder, state["plans"][stage], group, state["auth"], model, inspect=True)
    return dict(state="RUNTIME_ERROR", read_only=True, stage=stage, group=group, metrics=result["metrics"])


def execute(request: dict) -> dict:
    op, folder = request["op"], Path(request["folder"])
    if op == "select":
        return select(request["stage"], folder)
    auth = request["auth"]
    try:
        profile = select_profile(None, auth["profile"])
        identity = fingerprint(profile)
    except Hold:
        raise
    except (ValueError, OSError):
        raise Hold("profile_unavailable_or_incompatible") from None
    if op == "profile":
        return identity
    if identity != auth["identity"] or request["group"] not in ("C1", "C"):
        raise Hold("settings_drift")
    plan, group = request["plan"], request["group"]
    if op == "dispatch":
        _run(folder, plan, group, auth)
        return {}
    if op == "audit":
        return _audit(folder, plan, group, auth, profile.model)
    raise Hold("unknown_operation")


def main() -> None:
    result = {"error": "worker_failed"}
    with open(os.devnull, "w") as sink, redirect_stdout(sink), redirect_stderr(sink):
        try:
            if config.REPO_ROOT.resolve() != Path.cwd().resolve():
                raise Hold("wrong_solver")
            result = {"data": execute(json.loads(sys.stdin.buffer.read()))}
        except Hold as exc:
            result = {"error": str(exc)}
        except (Exception, SystemExit):
            pass  # Never relay arguments, model errors, local settings or tracebacks.
    print(json.dumps(result, ensure_ascii=True, allow_nan=False))


if __name__ == "__main__":
    main()
