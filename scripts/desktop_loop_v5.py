"""Loop v5. Local competition screens only. No Portal, remote writes or baseline promotion."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
from pathlib import Path
from time import time
from typing import Iterator

from ases.platform import lock_file
from . import desktop_v5_board as board
from . import desktop_v5_screen as screen
from .desktop_v5_screen import AUDITOR, require
from .desktop_v5_trees import DIRECTIONS

LANES = {d[:2]: d for d in DIRECTIONS}


def lanes(raw: str | None, *, check: bool = False) -> list[str]:
    if raw is None:
        return list(DIRECTIONS if check else DIRECTIONS[:-1])
    values = raw.split(",")
    require(len(values) == len(set(values)) and set(values) <= LANES.keys(), "bad_lanes")
    return [LANES[v] for v in values]


@contextmanager
def runner() -> Iterator[None]:
    """No overlapping invocations of the evaluator. Status and unrelated tickets stay available."""
    board.STORE.mkdir(parents=True, exist_ok=True)
    with (board.STORE / "runner.lock").open("a+b") as f:
        lock_file(f, blocking=False)
        yield


def checks(names: list[str]) -> dict:
    with board.transaction() as state:
        root = Path(state["root"])
        heads = {**state["heads"], "audit": state["auditor"]}
        for d in names + ["audit"]:
            state["checked"].pop(d, None)

    def one(d: str) -> tuple[str, str]:
        try:
            if d == "audit":
                screen.check(root / ".audit", AUDITOR, heads[d])
            else:
                with board.transaction() as state:
                    board.available(state, d)
                screen.check(root, d, heads[d])
            with board.transaction() as state:
                if d != "audit":
                    board.available(state, d)
                    require(heads[d] == state["heads"][d], "head_drift")
                state["checked"][d] = heads[d]
            return d, "OK"
        except (OSError, ValueError) as exc:
            return d, board.safe_reason(exc)

    with ThreadPoolExecutor(max_workers=2) as pool:
        return dict(pool.map(one, ["audit", *names]))


def process(cycle: str, name: str, *, audit_only: bool = False) -> None:
    with board.transaction() as state:
        job = state["cycles"][cycle]["jobs"][name]
        if audit_only:
            require(job["state"] in ("UNCERTAIN", "RUNNING"), "not_recoverable")
        elif job["state"] != "QUEUED":
            return
        job.update(state="RUNNING", started=job.get("started", time()))
    try:
        result = screen.execute(Path(state["root"]), job, state["auth"], state["auditor"],
                                audit_only=audit_only)
        finished = dict(state="AUDITED", result=result)
    except Exception as exc:
        # An interrupted process may have paid for some or all arms. Never re-run it here.
        finished = dict(state="HELD" if audit_only else "UNCERTAIN", reason=board.safe_reason(exc))
    with board.transaction() as state:
        job = state["cycles"][cycle]["jobs"][name]
        require(job["state"] == "RUNNING", "unexpected_job_state")
        if audit_only:
            job["reconciled"] = True
            job["original_reason"] = job.pop("reason", "interrupted")
        job.update(finished, finished=time())


def run(cycle: int, spec: dict) -> dict:
    with board.transaction() as state:
        require(not any(j["state"] == "RUNNING" for j in board.all_jobs(state)), "reconcile_running")
        item = board.schedule(state, cycle, spec)
        if not item["answers"]:
            return item
        parallel = state["auth"]["parallel"]
        todo = [d for d, j in item["jobs"].items() if j["state"] == "QUEUED"]
    with ThreadPoolExecutor(max_workers=parallel) as pool:
        list(pool.map(lambda name: process(str(cycle), name), todo))
    with board.transaction() as state:
        return state["cycles"][str(cycle)]


def progress(root: Path, job: dict) -> dict:
    """Local file activity only. Never infer a score or retry decision from file size."""
    if job["state"] != "RUNNING":
        return job
    sizes = {}
    for arm in job["arms"]:
        try:
            entry = (screen.folder(root, job) / arm / "results.jsonl").stat()
            sizes[arm] = {"bytes": entry.st_size, "updated": entry.st_mtime}
        except OSError:
            sizes[arm] = None
    return dict(job, elapsed_seconds=max(0, int(time() - job["started"])), result_files=sizes)


def command(argv: list[str] | None = None) -> dict:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    actions = parser.add_subparsers(dest="action", required=True)
    init = actions.add_parser("prepare")
    init.add_argument("--root", type=Path, required=True)
    init.add_argument("--changes", type=int, default=8, help="Maximum development tickets, including blocked ones")
    actions.add_parser("check").add_argument("--lanes")
    auth = actions.add_parser("authorize")
    auth.add_argument("--profile", required=True)
    auth.add_argument("--per-arm", type=float, required=True)
    auth.add_argument("--max-usd", type=float, required=True)
    auth.add_argument("--answers", type=int, required=True)
    auth.add_argument("--parallel", type=int, default=2)
    actions.add_parser("status").add_argument("--cycle", type=int)
    for verb in ("plan", "run"):
        p = actions.add_parser(verb)
        p.add_argument("--lanes", help="Comma-separated directions 01 through 07")
        choice = p.add_mutually_exclusive_group()
        choice.add_argument("--ids", help="Explicit public IDs for one lane, e.g. one non-prefix case")
        choice.add_argument("--failed-from", type=int)
        p.add_argument("--guard", action="store_true", help="Include one previously passing case")
        p.add_argument("--limit", type=int, help="Default one case, or all prior failures")
        if verb == "run":
            p.add_argument("--cycle", type=int, required=True)
    for verb in ("develop", "receive", "reconcile"):
        p = actions.add_parser(verb)
        p.add_argument("--lane", required=True, choices=LANES)
        if verb == "receive":
            p.add_argument("--receipt", type=Path, required=True)
        if verb == "reconcile":
            p.add_argument("--cycle", type=int, required=True)
            p.add_argument("--idle", action="store_true", required=True, help="Confirmed original process stopped")
    args = parser.parse_args(argv)
    action = args.action
    if action == "prepare":
        return board.initialize(args.root, args.changes)
    if action in ("run", "plan"):
        selected = None if args.failed_from is not None and args.lanes is None else lanes(args.lanes)
        spec = dict(lanes=selected, ids=args.ids, limit=args.limit,
                    failed_from=args.failed_from, guard=args.guard)
        if action == "plan":
            with board.transaction() as state:
                return board.schedule(state, 0, spec, preview=True)
        with runner():
            return run(args.cycle, spec)
    if action == "check":
        with runner():
            return checks(lanes(args.lanes, check=True))
    if action == "reconcile":
        with runner():
            process(str(args.cycle), LANES[args.lane], audit_only=True)
    with board.transaction() as state:
        if action == "authorize":
            board.authorize(state, args.profile, args.per_arm, args.max_usd, args.answers, args.parallel)
        if action == "develop":
            return board.develop(state, LANES[args.lane])
        if action == "receive":
            return board.record(state, LANES[args.lane], json.loads(args.receipt.read_bytes()))
        if action in ("status", "reconcile") and args.cycle is not None:
            item = state["cycles"][str(args.cycle)]
            return dict(item, jobs={d: progress(Path(state["root"]), j) for d, j in item["jobs"].items()})
        return board.summary(state)


def main() -> int:
    try:
        report = command()
        print(board.encode(report))
        if "jobs" in report:
            ok = {"AUDITED", "NO_FAILURES"}
            if report["preview"]:
                ok.add("QUEUED")
            return 0 if all(j["state"] in ok for j in report["jobs"].values()) else 2
        if "audit" in report and any(v != "OK" for v in report.values()):
            return 2
        return 0
    except BlockingIOError:
        print('{"error":"runner_busy"}')
    except (KeyError, TypeError, ValueError, OSError, AttributeError, OverflowError) as exc:
        print(board.encode({"error": board.safe_reason(exc)}))
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
