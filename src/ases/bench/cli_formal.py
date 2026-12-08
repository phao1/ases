"""Command line lifecycle of a formal v2 acceptance run."""

import argparse
import json
import math
import os
import sys
from collections import defaultdict
from hashlib import sha256
from pathlib import Path
from statistics import median

from ases import config
from ases.agents.isolation import ISOLATIONS, resolve_isolation
from ases.agents.kernels import KernelUnavailable, kernel_choice, resolve_kernel
from ases.core.techniques import Techniques
from ases.models import ModelProfile, load_profiles, select_profile

from .cli_run import FrozenExperiment, experiment_lock, run_experiment
from .formal_v2 import LOCAL_KERNELS, TASK_MIX, FrozenProtocol, freeze, load_frozen, model_hash, verify_source
from .formal_v2_report import build_formal_report
from .report import latest_results, write_markdown
from .runners import user_b0_output
from .schema import Task, read_results, read_tasks

DEFAULT_CALLS = {"C": 12, "B": 12, "B0": 1, "C1": 8}
DEFAULT_SECONDS_PER_CALL = 30


def _model_args(parser: argparse.ArgumentParser, *, required: bool = False) -> None:
    parser.add_argument("--model-profile", metavar="NAME", required=required)
    parser.add_argument("--models-file", type=Path)


def register(subparsers: argparse._SubParsersAction) -> None:
    formal = subparsers.add_parser("formal", help="freeze, check, run or report an ecc-v2 experiment")
    commands = formal.add_subparsers(dest="formal_command", required=True)
    init = commands.add_parser("init", help="freeze new seeds and generate the task files")
    _model_args(init, required=True)
    init.add_argument("--out", type=Path, required=True)
    init.add_argument("--small", type=int, default=200_000)
    init.add_argument("--big", type=int, default=1_000_000)
    init.add_argument("--repo-tokens", type=int, help="repository target (default: 900K, scaled for smaller windows)")
    init.add_argument("--seeds", type=int, default=3)
    init.add_argument("--reps", type=int, default=2)
    init.add_argument("--tech", action="append", default=[], metavar="NAME=VALUE[,NAME=VALUE]")
    init.add_argument("--ablation-report", type=Path)
    init.add_argument("--pilot", type=Path)
    init.add_argument("--accept-estimated", action="store_true")
    init.add_argument("--kernel", choices=LOCAL_KERNELS)
    init.add_argument("--isolation", choices=ISOLATIONS)
    init.add_argument("--concurrency", type=int, default=2)
    init.add_argument("--budget", type=float, default=18.0, help="total budget for priced models in USD")
    init.set_defaults(handler=_init)
    for name, handler, help_text in (
        ("check", _check, "verify the frozen files and local runtime without model calls"),
        ("run", _run, "run the frozen seed sequence or resume it"),
        ("report", _report, "evaluate the results and write report.md"),
    ):
        command = commands.add_parser(name, help=help_text)
        command.add_argument("directory", type=Path)
        _model_args(command)
        command.set_defaults(handler=handler)


def _pilot_medians(pilot: Path) -> dict[tuple[str, str], tuple[float, float]]:
    task_types = {}
    manifest = pilot / "exp.json"
    if manifest.is_file():
        task_path = json.loads(manifest.read_text(encoding="utf-8")).get("tasks")
        if isinstance(task_path, str):
            path = pilot / task_path
            if not path.is_file():
                path = pilot / "tasks.jsonl"
            if path.is_file():
                task_types = {task.id: task.type for task in read_tasks(path)}
    samples = defaultdict(list)
    for row in latest_results(read_results(pilot / "results.jsonl")).values():
        if row.error.startswith("infra:") or row.n_calls < 1:
            continue
        sample = row.n_calls, row.secs
        samples[row.group, ""].append(sample)
        if kind := task_types.get(row.task_id):
            samples[row.group, kind].append(sample)
    if not samples:
        raise ValueError("Pilot contains no completed runs with model calls")
    return {key: (median(calls for calls, _ in rows), median(secs for _, secs in rows))
            for key, rows in samples.items()}


def _estimate(protocol: FrozenProtocol, pilot: dict[tuple[str, str], tuple[float, float]]) -> None:
    cells = calls = seconds = measured = 0
    for group, kind in protocol.plan.techniques:
        n = len(protocol.settings.seeds) * protocol.settings.reps * TASK_MIX[kind]
        typical = pilot.get((group, kind)) or pilot.get((group, ""))
        if typical is not None:
            measured += n
        else:
            typical = DEFAULT_CALLS[group], DEFAULT_CALLS[group] * DEFAULT_SECONDS_PER_CALL
        cells += n
        calls += n * typical[0]
        seconds += n * typical[1]
    print(f"{cells:,} runs, approximately {calls:,.0f} model calls and {seconds / 3600:,.1f} serial hours "
          f"({seconds / 3600 / protocol.concurrency:,.1f} hours at concurrency {protocol.concurrency}).")
    if measured:
        print(f"Pilot medians applied to {measured:,}/{cells:,} planned runs.")
    if measured < cells:
        print("Estimates without pilot data use assumed calls per group and 30 seconds per call.")


def _init(args: argparse.Namespace) -> None:
    source = verify_source()
    if args.seeds < 3 or min(args.reps, args.concurrency) < 1 or not 0 <= args.budget < math.inf:
        raise ValueError("Expected at least three seeds, positive reps and concurrency, and a finite nonnegative budget")
    if not 0 < args.small < args.big:
        raise ValueError("Expected 0 < small < big")
    profile = select_profile(args.models_file, args.model_profile)
    profile.check_window("B/B0", args.big)
    output = user_b0_output(args.big)
    if not profile.builtin:
        output = profile.output_limit(output, args.big)
    # Keep room for B0's answer, file headings, and request framing on smaller models.
    default_target = min(900_000, args.big * 9 // 10, (args.big - output - 384) * 92 // 100)
    target = default_target if args.repo_tokens is None else args.repo_tokens
    if not 0 < target < args.big:
        raise ValueError("Expected a positive repo target below big")
    choice = kernel_choice(args.kernel)
    if choice in (None, "auto"):
        choice = "pi"
    if choice not in LOCAL_KERNELS:
        raise ValueError("Formal v2 requires a local Pi or OpenCode kernel")
    kernel = resolve_kernel(choice)
    isolation = resolve_isolation(args.isolation)
    techniques = Techniques.from_flags(args.tech)
    pilot = _pilot_medians(args.pilot) if args.pilot is not None else {}
    ablation = sha256(args.ablation_report.read_bytes()).hexdigest() if args.ablation_report is not None else None
    if ablation is None:
        print("Warning: no ablation report referenced. Use --ablation-report to register its SHA-256.", file=sys.stderr)
    root = args.out.resolve()
    if root.is_relative_to(config.REPO_ROOT / "src"):
        raise ValueError("The formal output directory must be outside src/")
    with experiment_lock(root):
        protocol = freeze(root, source=source, profile=profile, kernel=kernel, isolation=isolation.mode,
                          small=args.small, big=args.big, target=target, seed_count=args.seeds, reps=args.reps,
                          techniques=techniques, budget=args.budget, concurrency=args.concurrency,
                          accept_estimated=args.accept_estimated, ablation_sha256=ablation)
    print(f"Frozen {protocol.settings.path} (SHA-256 {protocol.settings.sha256}).")
    _estimate(protocol, pilot)


def _select_model(args: argparse.Namespace, protocol: FrozenProtocol) -> ModelProfile:
    name = args.model_profile or os.environ.get("ASES_MODEL_PROFILE")
    if name is not None:
        profile = select_profile(args.models_file, name)
    else:
        same_id = [p for p in load_profiles(args.models_file).values()
                   if model_hash(p) == protocol.plan.model_id_sha256]
        matching = [p for p in same_id if p.context_window == protocol.context_window]
        if len(matching) > 1:
            raise ValueError("Multiple local profiles match the protocol. Choose one with --model-profile.")
        if not matching:
            if same_id:
                raise ValueError("Model context window differs from the frozen context window")
            raise ValueError("Model ID SHA-256 mismatch: no local profile matches the frozen model ID")
        [profile] = matching
    if model_hash(profile) != protocol.plan.model_id_sha256:
        raise ValueError("Model ID SHA-256 mismatch")
    if profile.context_window != protocol.context_window:
        raise ValueError("Model context window differs from the frozen context window")
    profile.check_window("B/B0", protocol.settings.big_window)
    return profile


def _verify(args: argparse.Namespace, root: Path) -> tuple[
    FrozenProtocol, ModelProfile, FrozenExperiment, dict[int, tuple[Path, list[Task]]],
]:
    protocol = load_frozen(root)
    verify_source(protocol.src_tree)
    tasks = {seed: protocol.read_seed(seed) for seed in protocol.settings.seeds}
    profile = _select_model(args, protocol)
    try:
        kernel = resolve_kernel(protocol.kernel_name)
    except KernelUnavailable as exc:
        raise ValueError(f"Frozen kernel {protocol.kernel_name} unavailable. {exc}") from None
    if kernel.name != protocol.kernel_name:
        raise ValueError("Kernel name differs from the frozen kernel")
    if kernel.version != protocol.kernel_version:
        raise ValueError(f"Kernel version differs from the frozen version ({protocol.kernel_version} → {kernel.version})")
    isolation = resolve_isolation(protocol.isolation, warn=False)
    return protocol, profile, FrozenExperiment(protocol.plan, kernel, isolation), tasks


def _check(args: argparse.Namespace) -> None:
    protocol, _, _, _ = _verify(args, args.directory.resolve())
    print(f"Dry run passed for {len(protocol.settings.seeds)} seeds. No model calls were made.")


def _run(args: argparse.Namespace) -> int:
    root = args.directory.resolve()
    with experiment_lock(root):
        protocol, profile, frozen, seeds = _verify(args, root)
        settings = protocol.settings
        budget = settings.budget_usd / len(settings.seeds)
        for seed, (path, tasks) in seeds.items():
            verify_source(protocol.src_tree)
            if sha256(path.read_bytes()).hexdigest() != settings.task_sha256[str(seed)]:
                raise ValueError(f"Seed {seed} task SHA-256 mismatch")
            print(f"Running seed {seed}.", flush=True)
            options = argparse.Namespace(
                tasks=path, reps=settings.reps, concurrency=protocol.concurrency,
                small_window=settings.small_window, big_window=settings.big_window, env_file=None,
                allow_code_change=True, keep_workdirs=False, kernel=protocol.kernel_name,
                isolation=protocol.isolation, sandbox_tests=protocol.isolation == "bwrap",
            )
            code = run_experiment(options, list(settings.groups), tasks, Techniques(), exp=path.parent,
                                  budget=budget, profile=profile, frozen=frozen)
            if code:
                return code
    return 0


def _report(args: argparse.Namespace) -> None:
    root = args.directory.resolve()
    with experiment_lock(root):
        protocol, _, _, tasks = _verify(args, root)
        report = build_formal_report(protocol, tasks)
        path = write_markdown(root / "report.md", report)
    print(report.splitlines()[0])
    print(path)
