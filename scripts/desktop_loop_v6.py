"""Loop v6. Preselect locally, measure a solo/team pair, expand only on a linked win."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from ases.platform import lock_file
from . import desktop_v5_board as tickets
from . import desktop_v5_screen as screen
from . import desktop_v6_control as control
from .desktop_v5_trees import DIRECTIONS

LANES = {name[:2]: name for name in DIRECTIONS}


def command(argv: list[str] | None = None) -> dict:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="op", required=True)
    initialize = commands.add_parser("prepare", help="isolate the solver and eight development lanes")
    initialize.add_argument("--root", type=Path, required=True)
    initialize.add_argument("--changes", type=int, default=0)
    commands.add_parser("plan", help="freeze all three development tasks offline")
    commands.add_parser("status", help="read the last durable checkpoint")
    commands.add_parser("inspect-failure", help="diagnose an archived cutoff without writing or dispatching").add_argument(
        "--archive", type=Path, required=True, help="original runs/desktop-loop/v6 directory")
    auth = commands.add_parser("authorize", help="bind a named local profile and caps without submitting")
    auth.add_argument("--profile", required=True)
    auth.add_argument("--per-arm", type=float, required=True)
    auth.add_argument("--usd", type=float, required=True)
    auth.add_argument("--answers", type=int, choices=(2, 4, 6), required=True)
    commands.add_parser("run", help="the only command that can spend model budget")
    commands.add_parser("reconcile", help="read back the existing attempt, never resubmit").add_argument(
        "--idle", required=True, action="store_true", help="confirmed the original runner has exited")
    for name in ("check", "develop", "receive"):
        sub = commands.add_parser(name)
        sub.add_argument("--lane", choices=LANES, required=True)
        if name == "receive":
            sub.add_argument("--receipt", required=True, type=Path)
    args = parser.parse_args(argv)
    if args.op == "inspect-failure":
        from .desktop_v6_worker import inspect_failure
        return inspect_failure(args.archive)
    if control.STORE.resolve() != control.STORE:
        raise ValueError("redirected_store")
    if args.op == "status":
        return control.summary(control.load())
    control.STORE.mkdir(exist_ok=True, parents=True)
    with (control.STORE / "v6.lock").open("a+b") as lock:
        lock_file(lock, blocking=False)
        if args.op == "prepare":
            return control.summary(control.prepare(args.root, args.changes))
        state = control.load()
        if args.op == "plan":
            control.plan(state)
        elif args.op == "authorize":
            control.authorize(state, args.profile, args.per_arm, args.usd, args.answers)
        elif args.op == "run":
            control.run(state)
        elif args.op == "reconcile":
            control.reconcile(state)
        else:
            lane = LANES[args.lane]
            if args.op == "check":
                root = Path(state["root"])
                screen.check(root, lane, state["heads"][lane])
                screen.check(root / ".audit", screen.AUDITOR, state["auditor"])
                return dict(direction=lane, state="CHECKED", head=state["heads"][lane])
            if args.op == "develop":
                reply = tickets.develop(state, lane)
            else:
                reply = tickets.record(state, lane, json.loads(args.receipt.read_bytes()))
            control.save(state)
            return reply
        return control.summary(state)


def main() -> int:
    try:
        print(tickets.encode(command()))
        return 0
    except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError) as exc:
        code = "busy" if isinstance(exc, BlockingIOError) else tickets.safe_reason(exc)
        print(tickets.encode(dict(state="HOLD", reason=code)), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
