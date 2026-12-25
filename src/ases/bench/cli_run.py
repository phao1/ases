"""Experiment CLI and lifecycle of the in-process gateway."""

import argparse
import hashlib
import json
import math
import sys
import threading
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from itertools import product
from pathlib import Path
from typing import get_args

from ases import config
from ases.platform import lock_file, run_git
from ases.agents.isolation import Isolation, resolve_isolation, work_root
from ases.agents.kernels import KernelSelection, KernelUnavailable, add_kernel_args, kernel_choice, resolve_kernel
from ases.agents.rlm import DockerRepl, configured_runner
from ases.bench.report import group_window, write_markdown, write_report
from ases.bench.runners import (
    CORE_GROUPS, GROUPS, RunContext, RunPlan, _run_id, run_many, run_techniques, validate_techniques,
)
from ases.bench.schema import QA_TYPES, SYNTHDOCS_TYPES, Task, TaskType, read_tasks
from ases.core.messages import PROTOCOLS
from ases.core.techniques import SPLIT_MODES, Techniques
from ases.gateway.client import ProxyClient
from ases.gateway.proxy import make_server
from ases.knowledge import PROFILES
from ases.ledger import Ledger
from ases.model_options import add_model_args, profile_from_args, read_key
from ases.models import ModelProfile
from ases.privacy import SecretRedactor


@dataclass(frozen=True)
class FrozenExperiment:
    plan: RunPlan
    kernel: KernelSelection
    isolation: Isolation


def register(subparsers: argparse._SubParsersAction) -> None:
    run = subparsers.add_parser("run", help="run benchmark tasks and write an ECC report")
    add_run_arguments(run, tasks_default=Path("bench/data/s0/dev.jsonl"))
    run.add_argument("--groups", default="A,B,B0,C")
    run.add_argument("--protocol", choices=PROTOCOLS, help="alias for --tech protocol=…")
    run.add_argument("--index-profile", choices=PROFILES, help="alias for --tech index=…")
    run.add_argument("--split", choices=SPLIT_MODES, help="alias for --tech split=…")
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
    parser.add_argument("--small-window", type=int, default=config.SMALL_WINDOW)
    parser.add_argument("--big-window", type=int, default=config.BIG_WINDOW)
    parser.add_argument("--model", help="override the upstream model ID in the selected profile")
    add_model_args(parser)
    add_kernel_args(parser)
    parser.add_argument("--only-types")
    parser.add_argument("--only-ids")
    parser.add_argument("--limit", type=int)
    parser.add_argument("--env-file", type=Path, default=Path(".env"))
    parser.add_argument("--keep-workdirs", action="store_true")
    parser.add_argument("--allow-code-change", action="store_true",
                        help="resume although HEAD changed (each row records its own git commit)")


def _report(args: argparse.Namespace) -> None:
    print(write_report(args.exp))


def _dirty() -> bool:
    # Only code changes make a result non-reproducible; docs/report edits during a run do not.
    out = run_git("status", "--porcelain", "--untracked-files=no", "--", "src", cwd=config.REPO_ROOT,
                  capture_output=True, encoding="utf-8", errors="replace")
    return bool(out.stdout.strip())


def csv_values(text: str) -> list[str]:
    return list(dict.fromkeys(item.strip() for item in text.split(",") if item.strip()))


def select_tasks(args: argparse.Namespace, groups: list[str], profile: ModelProfile) -> list[Task]:
    if (min(args.reps, args.concurrency) < 1 or not 0 <= args.budget < math.inf
            or (args.limit is not None and args.limit < 1)):
        raise ValueError("reps, concurrency and limit must be positive and budget finite and nonnegative")
    for group in groups:
        profile.check_window(group, group_window(group, args.small_window, args.big_window))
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
    techniques = Techniques.from_flags(args.tech).with_aliases(
        index_profile=args.index_profile, protocol=args.protocol, split=args.split)
    profile = profile_from_args(args)
    return run_experiment(args, groups, select_tasks(args, groups, profile), techniques,
                          exp=args.exp, budget=args.budget, profile=profile)


def run_experiment(args: argparse.Namespace, groups: list[str], tasks: list[Task], techniques: Techniques, *,
                   exp: Path, budget: float, profile: ModelProfile, frozen: FrozenExperiment | None = None) -> int:
    port = getattr(args, "proxy_port", None)
    key = read_key(profile, args.env_file if port is None else None)
    redact = SecretRedactor(key, base_url=profile.base_url, header_values=profile.headers().values())
    try:
        if frozen is None:
            validate_techniques(techniques, groups, tasks)
        exp = exp.resolve()
        with experiment_lock(exp):
            return _run_locked(args, groups, tasks, techniques, exp=exp, budget=budget,
                               profile=profile, key=key, redact=redact, port=port, frozen=frozen)
    except (OSError, ValueError) as exc:
        raise ValueError(redact.text(str(exc))) from None


@contextmanager
def experiment_lock(exp: Path) -> Iterator[None]:
    exp.mkdir(parents=True, exist_ok=True)
    with (exp / ".exp.lock").open("a+b") as lock:
        lock_file(lock)
        yield


def _same_techniques(previous: dict, techniques: Techniques, groups: list[str], tasks: list[Task]) -> bool:
    techniques = techniques.for_resume()
    if "techniques" in previous:
        return Techniques.parse(previous["techniques"]).for_resume() == techniques
    # Before technique flags, SynthDocs always used knowledge and v2 in the core groups.
    legacy = Techniques(index=previous.get("index_profile", "auto"), protocol=previous.get("protocol", "auto"))
    if replace(techniques, index=legacy.index, protocol=legacy.protocol) != legacy:
        return False
    if any(group not in CORE_GROUPS for group in groups) and (legacy.protocol == "v2") != (techniques.protocol == "v2"):
        return False
    return all(run_techniques(legacy if task.type not in SYNTHDOCS_TYPES else Techniques(), group, task)
               == run_techniques(techniques, group, task) for task in tasks for group in groups)


def _run_locked(args: argparse.Namespace, groups: list[str], tasks: list[Task], techniques: Techniques, *,
                exp: Path, budget: float, profile: ModelProfile, key: str | None,
                redact: SecretRedactor, port: int | None, frozen: FrozenExperiment | None = None) -> int:
    ledger = Ledger(exp / "ledger.jsonl")
    meta_path = exp / "exp.json"
    revision = run_git("rev-parse", "HEAD", cwd=config.REPO_ROOT,
                       capture_output=True, encoding="utf-8", errors="replace").stdout.strip()
    private = {"handler", "models_file", "upstream_base_url", "api_key_env", "env_file",
               "tech", "protocol", "index_profile", "split", "switches", "group"}
    settings = {name: str(value) if isinstance(value, Path) else value
                for name, value in vars(args).items() if name not in private}
    if techniques.protocol == "v2":
        settings["protocol"] = "v2"
    settings.update(tasks=str(args.tasks.resolve()), tasks_sha256=hashlib.sha256(args.tasks.read_bytes()).hexdigest(),
                    git_commit=revision, groups=",".join(groups), exp=str(exp), budget=budget,
                    context_window=profile.context_window)
    if frozen is None:
        settings.update(model=profile.model, model_profile=profile.name,
                        index_profile="code" if techniques.index == "auto" else techniques.index,
                        techniques=techniques.to_dict())
    else:
        settings.update(frozen.plan.identity())
    settings = {name: redact.json(value) for name, value in settings.items()}
    previous = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.exists() else {}
    if previous:
        if previous.get("formal_protocol_sha256") != settings.get("formal_protocol_sha256"):
            raise ValueError("Cannot resume this experiment with a different frozen formal protocol")
        if frozen is None and not _same_techniques(previous, techniques, groups, tasks):
            raise ValueError("Cannot resume this experiment with different techniques")
        previous.setdefault("model_profile", "deepseek-flash")
        keys = ["tasks_sha256", "small_window", "big_window", "context_window"]
        keys += ["model", "model_profile"] if frozen is None else ["model_id_sha256"]
        if not args.allow_code_change:
            keys.append("git_commit")
        for name in keys:
            if name in previous and settings[name] != previous[name]:
                raise ValueError(f"Cannot resume this experiment with a different {name}")
        if previous.get("sandbox_tests", False) != args.sandbox_tests:
            raise ValueError("Cannot resume this experiment with different test isolation")

    requested = kernel_choice(args.kernel)
    saved_kernel = previous.get("kernel") or ("pi-docker" if "pi_image" in previous else None)
    previous_kernel = kernel_choice(saved_kernel) if saved_kernel is not None else None
    if previous_kernel and requested not in (None, "auto", previous_kernel):
        raise ValueError("Cannot resume this experiment with a different kernel")
    choice = requested or previous_kernel or ("pi" if groups == ["R"] else None)
    kernel = frozen.kernel if frozen is not None else None
    if frozen is None:
        try:
            kernel = resolve_kernel(choice)
        except KernelUnavailable:
            if (requested or previous_kernel or {"A", "B"}.intersection(groups)
                    or "C" in groups and any(task.type not in QA_TYPES for task in tasks)):
                raise
    kernel_name = kernel.name if kernel else None
    if (previous_kernel or "kernel" in previous) and kernel_name != previous_kernel:
        raise ValueError("Cannot resume this experiment with a different kernel")
    settings.update(kernel=kernel_name, kernel_version=kernel.version if kernel else None)
    if previous.get("kernel_version") and previous["kernel_version"] != settings["kernel_version"]:
        raise ValueError("Cannot resume this experiment with a different kernel version")
    if kernel and kernel.image_id:
        settings["pi_image"] = redact.text(kernel.image_id)
        if "pi_image" in previous and settings["pi_image"] != previous["pi_image"]:
            raise ValueError("Cannot resume this experiment with a different pi_image")

    local = kernel is not None and kernel.local
    use_local_repl = local or getattr(args, "rlm_local", False)
    isolation = frozen.isolation if frozen is not None else (
        resolve_isolation(args.isolation) if use_local_repl or args.sandbox_tests else None)
    settings.pop("isolation", None)
    if isolation is not None:
        settings["isolation"] = isolation.mode
    if "isolation" in previous and settings.get("isolation") != previous["isolation"]:
        raise ValueError("Cannot resume this experiment with different isolation")
    if port is None and profile.needs_key and not key:
        print(f"{profile.api_key_env or 'A key file'} is required to start the proxy.", file=sys.stderr)
        return 2
    if local:
        work_root(exp)
    rlm = (configured_runner(local=use_local_repl, batch=args.rlm_batch, isolation=isolation)
           if "R" in groups else None)
    if rlm is not None and isinstance(rlm.repl, DockerRepl):
        settings["rlm_image"] = redact.text(rlm.repl.image)
    with ExitStack() as stack:
        cancelled = threading.Event() if local or not profile.builtin or "R" in groups else None
        if port is None:
            gateway_options = {}
            if frozen is not None:
                gateway_options.update(
                    estimate_unmetered=True,
                    job_windows={_run_id(group, task, rep): group_window(group, args.small_window, args.big_window)
                                 for group, task, rep in product(groups, tasks, range(args.reps))
                                 if (group, task.type) in frozen.plan.techniques},
                )
            server = stack.enter_context(make_server(0, key, ledger, budget, profile=profile, cancelled=cancelled,
                                                     **gateway_options))
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
            thread.start()
            stack.callback(thread.join)
            stack.callback(server.shutdown)
            port = server.server_port
        write_markdown(meta_path, json.dumps(settings, indent=2) + "\n")
        llm = ProxyClient(port=port, model=profile.model, timeout_s=profile.client_timeout_s)
        pi = (kernel.create(port, exp / "pi", profile=profile, redact=redact, cancelled=cancelled,
                            isolation=isolation or Isolation()) if kernel else None)
        ctx = RunContext(exp, ledger, llm, pi, small_window=args.small_window, big_window=args.big_window, port=port,
                         git_commit=revision + ("+dirty" if _dirty() else ""), rlm=rlm, record_handoffs=True,
                         techniques=techniques, cancelled=cancelled, profile=profile, redact=redact,
                         kernel=kernel, isolation=isolation if local else None,
                         test_isolation=isolation if args.sandbox_tests else None,
                         plan=frozen.plan if frozen is not None else None)
        run_many(groups, tasks, ctx, reps=args.reps, concurrency=args.concurrency,
                 budget_usd=budget, results_path=exp / "results.jsonl", keep_workdirs=args.keep_workdirs)
    print(redact.text(str(write_report(exp))))
    return 0
