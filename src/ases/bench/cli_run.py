"""Experiment CLI and lifecycle of the in-process gateway."""

import argparse
import fcntl
import hashlib
import json
import subprocess
import sys
import threading
from contextlib import ExitStack
from pathlib import Path
from typing import get_args

from ases import config
from ases.agents.isolation import Isolation, resolve_isolation, work_root
from ases.agents.kernels import KernelUnavailable, add_kernel_args, kernel_choice, resolve_kernel
from ases.agents.rlm import DockerRepl, configured_runner
from ases.bench.report import group_window, write_report
from ases.bench.runners import GROUPS, RunContext, run_many
from ases.bench.schema import QA_TYPES, Task, TaskType, read_tasks
from ases.core.messages import PROTOCOLS
from ases.gateway.client import ProxyClient
from ases.gateway.proxy import make_server
from ases.knowledge import PROFILES
from ases.ledger import Ledger
from ases.model_options import add_model_args, profile_from_args, read_key
from ases.models import ModelProfile
from ases.privacy import SecretRedactor


def register(subparsers: argparse._SubParsersAction) -> None:
    run = subparsers.add_parser("run", help="run benchmark tasks and write an ECC report")
    run.add_argument("--tasks", type=Path, default=Path("bench/data/s0/dev.jsonl"))
    run.add_argument("--groups", default="A,B,B0,C")
    run.add_argument("--protocol", choices=PROTOCOLS, default="v1")
    run.add_argument("--index-profile", choices=PROFILES, default="code")
    run.add_argument("--small-window", type=int, default=config.SMALL_WINDOW)
    run.add_argument("--big-window", type=int, default=config.BIG_WINDOW)
    add_model_args(run)
    add_kernel_args(run)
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


def _dirty() -> bool:
    # Only code changes make a result non-reproducible; docs/report edits during a run do not.
    out = subprocess.run(["git", "status", "--porcelain", "--untracked-files=no", "--", "src"],
                         cwd=config.REPO_ROOT, capture_output=True, text=True)
    return bool(out.stdout.strip())


def _csv(text: str) -> list[str]:
    return list(dict.fromkeys(item.strip() for item in text.split(",") if item.strip()))


def _run(args: argparse.Namespace) -> int:
    profile = profile_from_args(args)
    groups = _csv(args.groups)
    if not groups or set(groups).difference(GROUPS):
        raise ValueError(f"groups must be selected from {','.join(GROUPS)}")
    if (min(args.reps, args.concurrency) < 1 or not args.budget >= 0
            or args.limit is not None and args.limit < 1):
        raise ValueError("reps, concurrency and limit must be positive and budget nonnegative")
    for group in groups:
        profile.check_window(group, group_window(group, args.small_window, args.big_window))
    key = read_key(profile, args.env_file if args.proxy_port is None else None)
    redact = SecretRedactor(key, base_url=profile.base_url, header_values=profile.headers().values())
    try:
        return _run_experiment(args, groups, profile, key, redact)
    except (OSError, ValueError) as exc:
        raise ValueError(redact.text(str(exc))) from None


def _run_experiment(args: argparse.Namespace, groups: list[str], profile: ModelProfile,
                    key: str | None, redact: SecretRedactor) -> int:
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
    with (exp / ".exp.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return _run_locked(args, groups, tasks, exp, profile, key, redact)


def _run_locked(args: argparse.Namespace, groups: list[str], tasks: list[Task], exp: Path,
                profile: ModelProfile, key: str | None, redact: SecretRedactor) -> int:
    ledger = Ledger(exp / "ledger.jsonl")
    meta_path = exp / "exp.json"
    revision = subprocess.run(["git", "rev-parse", "HEAD"], cwd=config.REPO_ROOT,
                              capture_output=True, text=True).stdout.strip()
    private = {"handler", "models_file", "upstream_base_url", "api_key_env", "env_file"}
    settings = {k: str(v) if isinstance(v, Path) else v for k, v in vars(args).items() if k not in private}
    if args.protocol == "v1":
        del settings["protocol"]
    settings.update(tasks=str(args.tasks.resolve()), tasks_sha256=hashlib.sha256(args.tasks.read_bytes()).hexdigest(),
                    git_commit=revision, model=profile.model, model_profile=profile.name,
                    context_window=profile.context_window)
    settings = {name: redact.json(value) for name, value in settings.items()}
    previous = json.loads(meta_path.read_text()) if meta_path.exists() else {}
    if previous:
        if args.protocol != previous.get("protocol", "v1"):
            raise ValueError("Cannot resume this experiment with a different protocol")
        previous.setdefault("model_profile", "deepseek-flash")
        previous.setdefault("index_profile", "code")
        keys = ["tasks_sha256", "small_window", "big_window", "model", "model_profile",
                "context_window", "index_profile"]
        if not args.allow_code_change:
            keys.append("git_commit")
        for key_name in keys:
            if key_name in previous and settings[key_name] != previous[key_name]:
                raise ValueError(f"Cannot resume this experiment with a different {key_name}")
    requested = kernel_choice(args.kernel)
    previous_kernel = previous.get("kernel") or ("pi-docker" if "pi_image" in previous else None)
    if previous_kernel and requested not in (None, "auto", previous_kernel):
        raise ValueError("Cannot resume this experiment with a different kernel")
    choice = requested or previous_kernel or ("pi" if groups == ["R"] else None)
    try:
        kernel = resolve_kernel(choice)
    except KernelUnavailable:
        if (requested or previous_kernel or {"A", "B"}.intersection(groups)
                or "C" in groups and any(task.type not in QA_TYPES for task in tasks)):
            raise
        kernel = None
    if previous_kernel and (kernel is None or kernel.name != previous_kernel):
        raise ValueError("Cannot resume this experiment with a different kernel")
    settings.update(kernel=kernel.name if kernel else None, kernel_version=kernel.version if kernel else None)
    if previous.get("kernel_version") and previous["kernel_version"] != settings["kernel_version"]:
        raise ValueError("Cannot resume this experiment with a different kernel version")
    if args.proxy_port is None and profile.needs_key and not key:
        print(f"{profile.api_key_env or 'A key file'} is required to start the proxy.", file=sys.stderr)
        return 2
    if kernel and kernel.image_id:
        settings["pi_image"] = redact.text(kernel.image_id)
        if "pi_image" in previous and settings["pi_image"] != previous["pi_image"]:
            raise ValueError("Cannot resume this experiment with a different pi_image")
    local = kernel is not None and kernel.local
    use_local_repl = local or args.rlm_local
    isolation = resolve_isolation(args.isolation) if local or use_local_repl or args.sandbox_tests else None
    if local:
        work_root(exp)
    if isolation is not None:
        settings["isolation"] = isolation.mode
    else:
        settings.pop("isolation", None)
    rlm = (configured_runner(local=use_local_repl, batch=args.rlm_batch, isolation=isolation)
           if "R" in groups else None)
    if rlm is not None and isinstance(rlm.repl, DockerRepl):
        settings["rlm_image"] = redact.text(rlm.repl.image)
    with ExitStack() as stack:
        port = args.proxy_port
        cancelled = threading.Event() if local or not profile.builtin or "R" in groups else None
        if port is None:
            server = stack.enter_context(make_server(0, key, ledger, args.budget, profile=profile, cancelled=cancelled))
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
            thread.start()
            stack.callback(thread.join)
            stack.callback(server.shutdown)
            port = server.server_port
        meta_path.write_text(json.dumps(settings, indent=2) + "\n")
        llm = ProxyClient(port=port, model=profile.model, timeout_s=profile.client_timeout_s)
        pi = (kernel.create(port, exp / "pi", profile=profile, redact=redact, cancelled=cancelled,
                            isolation=isolation or Isolation()) if kernel else None)
        ctx = RunContext(exp, ledger, llm, pi, small_window=args.small_window, big_window=args.big_window, port=port,
                         git_commit=revision + ("+dirty" if _dirty() else ""), rlm=rlm,
                         record_handoffs=True, protocol=args.protocol, index_profile=args.index_profile,
                         cancelled=cancelled, profile=profile, redact=redact, kernel=kernel,
                         isolation=isolation if local else None,
                         test_isolation=isolation if args.sandbox_tests else None)
        run_many(groups, tasks, ctx, reps=args.reps, concurrency=args.concurrency,
                 budget_usd=args.budget, results_path=exp / "results.jsonl", keep_workdirs=args.keep_workdirs)
    print(redact.text(str(write_report(exp))))
    return 0
