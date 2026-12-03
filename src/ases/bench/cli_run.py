"""Experiment CLI and lifecycle of the in-process gateway."""

import argparse
import hashlib
import json
import os
import subprocess
import sys
import threading
from contextlib import ExitStack
from pathlib import Path
from typing import get_args

from ases import config
from ases.agents.pi import PiRunner
from ases.agents.rlm import DockerRepl, configured_runner
from ases.bench.report import write_report
from ases.bench.runners import GROUPS, RunContext, run_many
from ases.bench.schema import TaskType, read_tasks
from ases.core.messages import PROTOCOLS
from ases.gateway.client import ProxyClient
from ases.gateway.proxy import make_server
from ases.ledger import Ledger


def register(subparsers: argparse._SubParsersAction) -> None:
    run = subparsers.add_parser("run", help="run benchmark tasks and write an ECC report")
    run.add_argument("--tasks", type=Path, default=Path("bench/data/s0/dev.jsonl"))
    run.add_argument("--groups", default="A,B,B0,C")
    run.add_argument("--protocol", choices=PROTOCOLS, default="v1")
    run.add_argument("--exp", type=Path, required=True)
    run.add_argument("--reps", type=int, default=1)
    run.add_argument("--concurrency", type=int, default=2)
    run.add_argument("--budget", type=float, default=config.Budget().total_usd)
    run.add_argument("--only-types")
    run.add_argument("--only-ids")
    run.add_argument("--limit", type=int)
    run.add_argument("--env-file", type=Path, default=Path(".env"))
    run.add_argument("--proxy-port", type=int, help="existing gateway using EXP/ledger.jsonl")
    run.add_argument("--keep-workdirs", action="store_true")
    run.add_argument("--rlm-local", action="store_true", help="use the local RLM subprocess for trusted runs")
    run.add_argument("--rlm-batch", action="store_true", help="enable bounded parallel RLM sub-calls")
    run.add_argument("--allow-code-change", action="store_true",
                     help="resume although HEAD changed (each row records its own git commit)")
    run.set_defaults(handler=_run)
    report = subparsers.add_parser("report", help="rebuild an experiment report")
    report.add_argument("--exp", type=Path, required=True)
    report.set_defaults(handler=_report)


def _report(args: argparse.Namespace) -> None:
    print(write_report(args.exp))


def _image_id(image: str) -> str:
    out = subprocess.run(["docker", "image", "inspect", "-f", "{{.Id}}", image],
                         capture_output=True, text=True)
    return out.stdout.strip() or "unknown"


def _dirty() -> bool:
    # Only code changes make a result non-reproducible; docs/report edits during a run do not.
    out = subprocess.run(["git", "status", "--porcelain", "--untracked-files=no", "--", "src"],
                         cwd=config.REPO_ROOT, capture_output=True, text=True)
    return bool(out.stdout.strip())


def _csv(text: str) -> list[str]:
    return list(dict.fromkeys(item.strip() for item in text.split(",") if item.strip()))


def _run(args: argparse.Namespace) -> int:
    from ases.cli import _key_from_file

    groups = _csv(args.groups)
    if not groups or set(groups).difference(GROUPS):
        raise ValueError(f"groups must be selected from {','.join(GROUPS)}")
    if min(args.reps, args.concurrency) < 1 or args.budget < 0 or (args.limit is not None and args.limit < 1):
        raise ValueError("reps, concurrency and limit must be positive and budget nonnegative")
    tasks = read_tasks(args.tasks)
    if args.only_ids:
        ids = set(_csv(args.only_ids))
        if ids.difference(t.id for t in tasks):
            raise ValueError("unknown --only-ids value")
        tasks = [t for t in tasks if t.id in ids]
    if args.only_types:
        types = set(_csv(args.only_types))
        if types.difference(get_args(TaskType)):
            raise ValueError("unknown --only-types value")
        tasks = [t for t in tasks if t.type in types]
    tasks = tasks[:args.limit]
    if not tasks:
        raise ValueError("No tasks selected")
    exp = args.exp.resolve()
    exp.mkdir(parents=True, exist_ok=True)
    ledger = Ledger(exp / "ledger.jsonl")
    meta_path = exp / "exp.json"
    revision = subprocess.run(["git", "rev-parse", "HEAD"], cwd=config.REPO_ROOT,
                              capture_output=True, text=True).stdout.strip()
    settings = {k: str(v) if isinstance(v, Path) else v for k, v in vars(args).items() if k != "handler"}
    if args.protocol == "v1":
        del settings["protocol"]
    settings.update(tasks=str(args.tasks.resolve()), tasks_sha256=hashlib.sha256(args.tasks.read_bytes()).hexdigest(),
                    git_commit=revision, small_window=config.SMALL_WINDOW, big_window=config.BIG_WINDOW,
                    model=config.MODEL)
    if set(groups) - {"R"}:
        try:
            settings["pi_image"] = _image_id(config.PI_IMAGE)
        except FileNotFoundError:
            if "R" not in groups:
                raise
            settings["pi_image"] = "unknown"
    rlm = configured_runner(local=args.rlm_local, batch=args.rlm_batch) if "R" in groups else None
    if rlm is not None and isinstance(rlm.repl, DockerRepl):
        settings["rlm_image"] = rlm.repl.image
    if meta_path.exists():
        previous = json.loads(meta_path.read_text())
        if args.protocol != previous.get("protocol", "v1"):
            raise ValueError("Cannot resume this experiment with a different protocol")
        keys = ["tasks_sha256", "small_window", "big_window", "model", "pi_image"]
        if not args.allow_code_change:
            keys.append("git_commit")
        for k in keys:
            if k in previous and k in settings and settings[k] != previous[k]:
                raise ValueError(f"Cannot resume this experiment with a different {k}")
    with ExitStack() as stack:
        port = args.proxy_port
        if port is None:
            key = _key_from_file(args.env_file) or os.environ.get("DEEPSEEK_API_KEY")
            if not key:
                print("DEEPSEEK_API_KEY is required to start the proxy.", file=sys.stderr)
                return 2
            server = stack.enter_context(make_server(0, key, ledger, args.budget))
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            stack.callback(thread.join)
            stack.callback(server.shutdown)
            port = server.server_port
        meta_path.write_text(json.dumps(settings, indent=2) + "\n")
        ctx = RunContext(exp, ledger, ProxyClient(port=port), PiRunner(port=port, runs_dir=exp / "pi"),
                         small_window=config.SMALL_WINDOW, big_window=config.BIG_WINDOW, port=port,
                         git_commit=revision + ("+dirty" if _dirty() else ""), rlm=rlm,
                         record_handoffs=True, protocol=args.protocol)
        run_many(groups, tasks, ctx, reps=args.reps, concurrency=args.concurrency,
                 budget_usd=args.budget, results_path=exp / "results.jsonl", keep_workdirs=args.keep_workdirs)
    print(write_report(exp))
    return 0
