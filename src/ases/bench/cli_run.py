"""Experiment CLI and lifecycle of the in-process gateway."""

import argparse
import fcntl
import hashlib
import json
import math
import os
import subprocess
import sys
import threading
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import asdict
from pathlib import Path
from typing import get_args

from ases import config
from ases.agents.pi import LocalPiRunner, PiRunner
from ases.agents.rlm import DockerRepl, configured_runner
from ases.bench.report import write_markdown, write_report
from ases.bench.runners import GROUPS, RunContext, run_many, run_techniques
from ases.bench.schema import QA_TYPES, Task, TaskType, read_tasks
from ases.core.messages import PROTOCOLS
from ases.core.techniques import Techniques
from ases.gateway.client import ProxyClient
from ases.gateway.proxy import make_server
from ases.knowledge import PROFILES
from ases.ledger import Ledger


def register(subparsers: argparse._SubParsersAction) -> None:
    run = subparsers.add_parser("run", help="run benchmark tasks and write an ECC report")
    add_run_arguments(run, tasks_default=Path("bench/data/s0/dev.jsonl"))
    run.add_argument("--groups", default="A,B,B0,C")
    run.add_argument("--protocol", choices=PROTOCOLS, help="alias for --tech protocol=…")
    run.add_argument("--index-profile", choices=PROFILES, help="alias for --tech index=…")
    run.add_argument("--tech", action="append", default=[], metavar="NAME=VALUE[,NAME=VALUE]")
    run.add_argument("--proxy-port", type=int, help="existing gateway using EXP/ledger.jsonl")
    run.add_argument("--rlm-local", action="store_true", help="use the local RLM subprocess for trusted runs")
    run.add_argument("--rlm-batch", action="store_true", help="enable bounded parallel RLM sub-calls")
    run.set_defaults(handler=_run)
    report = subparsers.add_parser("report", help="rebuild an experiment report")
    report.add_argument("--exp", type=Path, required=True)
    report.set_defaults(handler=_report)


def add_run_arguments(parser: argparse.ArgumentParser, *, tasks_default: Path | None = None) -> None:
    parser.add_argument("--tasks", type=Path, default=tasks_default, required=tasks_default is None)
    parser.add_argument("--exp", type=Path, required=True)
    parser.add_argument("--reps", type=int, default=1)
    parser.add_argument("--concurrency", type=int, default=2)
    parser.add_argument("--budget", type=float, default=config.Budget().total_usd)
    parser.add_argument("--model", default=config.MODEL)
    parser.add_argument("--kernel", choices=("docker", "local"), default="docker", help="Pi execution backend")
    parser.add_argument("--only-types")
    parser.add_argument("--only-ids")
    parser.add_argument("--limit", type=int)
    parser.add_argument("--env-file", type=Path, default=Path(".env"))
    parser.add_argument("--keep-workdirs", action="store_true")
    parser.add_argument("--allow-code-change", action="store_true",
                        help="resume although HEAD changed (each row records its own git commit)")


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


def csv_values(text: str) -> list[str]:
    return list(dict.fromkeys(item.strip() for item in text.split(",") if item.strip()))


def select_tasks(args: argparse.Namespace) -> list[Task]:
    if (min(args.reps, args.concurrency) < 1 or not 0 <= args.budget < math.inf
            or (args.limit is not None and args.limit < 1)):
        raise ValueError("reps, concurrency and limit must be positive and budget finite and nonnegative")
    if not args.model.strip():
        raise ValueError("model must be nonempty")
    tasks = read_tasks(args.tasks)
    if args.only_ids:
        ids = set(csv_values(args.only_ids))
        if ids.difference(t.id for t in tasks):
            raise ValueError("unknown --only-ids value")
        tasks = [t for t in tasks if t.id in ids]
    if args.only_types:
        types = set(csv_values(args.only_types))
        if types.difference(get_args(TaskType)):
            raise ValueError("unknown --only-types value")
        tasks = [t for t in tasks if t.type in types]
    tasks = tasks[:args.limit]
    if not tasks:
        raise ValueError("No tasks selected")
    return tasks


def _run(args: argparse.Namespace) -> int:
    groups = csv_values(args.groups)
    if not groups or set(groups).difference(GROUPS):
        raise ValueError(f"groups must be selected from {','.join(GROUPS)}")
    techniques = Techniques.from_flags(args.tech).with_aliases(index_profile=args.index_profile, protocol=args.protocol)
    return run_experiment(args, groups, select_tasks(args), techniques, exp=args.exp, budget=args.budget)


def run_experiment(args: argparse.Namespace, groups: list[str], tasks: list[Task], techniques: Techniques, *,
                   exp: Path, budget: float) -> int:
    for task in tasks:
        for group in groups:
            run_techniques(techniques, group, task)
    exp = exp.resolve()
    with experiment_lock(exp):
        return _execute(args, groups, tasks, techniques, exp=exp, budget=budget)


@contextmanager
def experiment_lock(exp: Path) -> Iterator[None]:
    exp.mkdir(parents=True, exist_ok=True)
    with (exp / ".experiment.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _execute(args: argparse.Namespace, groups: list[str], tasks: list[Task], techniques: Techniques, *,
             exp: Path, budget: float) -> int:
    from ases.cli import _key_from_file

    ledger = Ledger(exp / "ledger.jsonl")
    meta_path = exp / "exp.json"
    revision = subprocess.run(["git", "rev-parse", "HEAD"], cwd=config.REPO_ROOT,
                              capture_output=True, text=True).stdout.strip()
    excluded = {"handler", "tech", "protocol", "index_profile", "switches", "group"}
    settings = {k: str(v) if isinstance(v, Path) else v for k, v in vars(args).items() if k not in excluded}
    if techniques.protocol == "v2":
        settings["protocol"] = "v2"
    settings.update(tasks=str(args.tasks.resolve()), tasks_sha256=hashlib.sha256(args.tasks.read_bytes()).hexdigest(),
                    git_commit=revision, small_window=config.SMALL_WINDOW, big_window=config.BIG_WINDOW,
                    groups=",".join(groups), exp=str(exp), budget=budget, techniques=asdict(techniques))
    uses_pi = bool({"A", "B"}.intersection(groups)) or ("C" in groups and any(task.type not in QA_TYPES for task in tasks))
    if uses_pi and args.kernel == "docker":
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
        old_techniques = Techniques.parse(previous["techniques"]) if "techniques" in previous else Techniques(
            index=previous.get("index_profile", "auto"), protocol="v2" if previous.get("protocol") == "v2" else "auto")
        if old_techniques != techniques:
            raise ValueError("Cannot resume this experiment with different techniques")
        previous.setdefault("kernel", "docker")
        keys = ["tasks_sha256", "small_window", "big_window", "model", "kernel", "pi_image"]
        if not args.allow_code_change:
            keys.append("git_commit")
        for k in keys:
            if k in previous and k in settings and settings[k] != previous[k]:
                raise ValueError(f"Cannot resume this experiment with a different {k}")
    with ExitStack() as stack:
        port = getattr(args, "proxy_port", None)
        key = None
        if port is None:
            key = _key_from_file(args.env_file) or os.environ.get("DEEPSEEK_API_KEY")
            if not key:
                print("DEEPSEEK_API_KEY is required to start the proxy.", file=sys.stderr)
                return 2
            server = stack.enter_context(make_server(0, key, ledger, budget))
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            stack.callback(thread.join)
            stack.callback(server.shutdown)
            port = server.server_port
        write_markdown(meta_path, json.dumps(settings, indent=2) + "\n")
        pi = None
        if uses_pi:
            if args.kernel == "local":
                pi = LocalPiRunner("pi", port=port, runs_dir=exp / "pi", model=args.model, api_key=key)
            else:
                pi = PiRunner(port=port, runs_dir=exp / "pi", model=args.model)
        ctx = RunContext(exp, ledger, ProxyClient(port=port, model=args.model), pi,
                         small_window=config.SMALL_WINDOW, big_window=config.BIG_WINDOW, port=port,
                         git_commit=revision + ("+dirty" if _dirty() else ""), rlm=rlm,
                         record_handoffs=True, techniques=techniques)
        run_many(groups, tasks, ctx, reps=args.reps, concurrency=args.concurrency,
                 budget_usd=budget, results_path=exp / "results.jsonl", keep_workdirs=args.keep_workdirs)
    print(write_report(exp))
    return 0
