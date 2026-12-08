"""Argument registration for benchmark generation."""

from __future__ import annotations

import argparse
from pathlib import Path
from tempfile import TemporaryDirectory

from ases.platform import rmtree

from ._patches import apply_patches
from .grade import grade
from .schema import read_tasks, write_jsonl
from .synth.edit_tasks import EDIT_BASE, EDIT_SEED, EDIT_TOKENS, make_edit_tasks
from .synth.embed import embed_tasks
from .synth.generator import generate
from .synth.tasks import make_tasks, prepare_workdir
from .synthdocs.generator import PRESETS, SUITES


def _gen_repo(args: argparse.Namespace) -> int:
    meta = generate(args.seed, args.tokens, args.out)
    print(f"Generated {meta.actual_tokens:,} estimated tokens in {args.out}")
    return 0


def _gen_tasks(args: argparse.Namespace) -> int:
    tasks = make_tasks(args.seed, args.tokens, args.work)
    write_jsonl(args.out, tasks)
    print(f"Wrote {len(tasks)} tasks to {args.out}")
    return 0


def _gen_embed(args: argparse.Namespace) -> int:
    tasks = embed_tasks(read_tasks(args.tasks), args.tokens, args.seed, args.work)
    write_jsonl(args.out, tasks)
    print(f"Wrote {len(tasks)} embedded tasks to {args.out}")
    return 0


def _gen_real(args: argparse.Namespace) -> int:
    from .real.tasks import make_tasks as make_real_tasks

    if args.out.resolve().is_relative_to(args.src.resolve()):
        raise ValueError("Real task output must be outside the pristine source tree")
    generation = make_real_tasks(args.src, args.seed, args.work)
    write_jsonl(args.out, generation.tasks)
    print(f"Tried {generation.tried} of {generation.catalogue_size} candidates "
          f"({generation.cache_hits} cached), kept {generation.kept}")
    print(f"Wrote {len(generation.tasks)} tasks to {args.out}")
    return 0


def _gen_synthdocs(args: argparse.Namespace) -> int:
    from .synthdocs import make_tasks

    requested = args.tokens.casefold()
    target = PRESETS[requested] if requested in PRESETS else int(requested)
    seed = args.seed if args.seed is not None else {"dev": 2020, "cross": 2501}[args.suite]
    tasks = make_tasks(seed, target, suite=args.suite)
    out = args.out or Path("bench/data/synthdocs") / args.suite / "tasks.jsonl"
    if out.suffix != ".jsonl":
        out /= "tasks.jsonl"
    write_jsonl(out, tasks)
    print(f"Wrote {len(tasks)} SynthDocs tasks to {out}")
    return 0


def _gen_edit(args: argparse.Namespace) -> int:
    tasks = make_edit_tasks(args.seed, args.tokens, args.work, base_tokens=args.base_tokens)
    write_jsonl(args.out, tasks)
    print(f"Wrote {len(tasks)} embedded edit tasks to {args.out}")
    return 0


def _check(args: argparse.Namespace) -> int:
    tasks = [task for task in read_tasks(args.tasks) if task.type in {"T1", "T3", "T4"}]
    if not tasks:
        raise ValueError("No T1, T3 or T4 tasks to check")
    passed = 0
    with TemporaryDirectory(prefix="ases-check-") as directory:
        work = Path(directory)
        repo = work / "repo"
        for task in tasks:
            reference = task.meta.get("reference_patch")
            if not task.hidden_tests or not reference:
                print(f"{task.id} FAIL missing hidden tests or reference patch")
                continue
            try:
                # The pristine embedded repo is cached once. Keep only one task
                # checkout at a time and use the same grader as the benchmark.
                prepare_workdir(task, repo)
                unpatched, before = grade(task, "", repo)
                apply_patches(repo, reference, label=task.id)
                patched, after = grade(task, "", repo)
            except (OSError, ValueError) as exc:
                print(f"{task.id} FAIL {exc}")
                continue
            finally:
                if repo.exists():
                    rmtree(repo)
            if unpatched:
                print(f"{task.id} FAIL original checkout passed ({before})")
            elif not patched:
                print(f"{task.id} FAIL reference checkout failed ({after})")
            else:
                passed += 1
                print(f"{task.id} OK")
    print(f"{passed}/{len(tasks)} edit tasks verified")
    return int(passed != len(tasks))


def register(subparsers: argparse._SubParsersAction) -> None:
    bench = subparsers.add_parser("bench", help="generate and check benchmark task suites")
    commands = bench.add_subparsers(dest="bench_command", required=True)
    docs = commands.add_parser("gen-synthdocs", help="generate read-only SynthDocs tasks")
    docs.add_argument("--suite", choices=SUITES, default="dev")
    docs.add_argument("--seed", type=int, help="first repository seed (cross uses four successive seeds)")
    docs.add_argument("--tokens", default="150k", help="token target per repo or preset: " + ", ".join(PRESETS))
    docs.add_argument("--out", type=Path, help="output JSONL path or directory")
    docs.set_defaults(handler=_gen_synthdocs)

    edit = commands.add_parser("gen-edit", help="generate embedded T1, T3 and T4 tasks")
    edit.add_argument("--seed", type=int, default=EDIT_SEED)
    edit.add_argument("--tokens", type=int, default=EDIT_TOKENS)
    edit.add_argument("--base-tokens", type=int, default=EDIT_BASE)
    edit.add_argument("--out", type=Path, default=Path("bench/data/s0-900k-edit/dev.jsonl"))
    edit.add_argument("--work", type=Path, default=Path("runs/work"))
    edit.set_defaults(handler=_gen_edit)

    check = commands.add_parser("check", help="check original and reference edit task checkouts")
    check.add_argument("--tasks", type=Path, required=True)
    check.set_defaults(handler=_check)

    repo = subparsers.add_parser("gen-repo", help="generate a SynthShop repo")
    repo.add_argument("--seed", required=True, type=int)
    repo.add_argument("--tokens", required=True, type=int)
    repo.add_argument("--out", required=True, type=Path)
    repo.set_defaults(handler=_gen_repo)

    tasks = subparsers.add_parser("gen-tasks", help="generate the 36 S0 benchmark tasks")
    tasks.add_argument("--seed", required=True, type=int)
    tasks.add_argument("--tokens", required=True, type=int)
    tasks.add_argument("--out", default=Path("bench/data/s0/dev.jsonl"), type=Path)
    tasks.add_argument("--work", default=Path("runs/work"), type=Path)
    tasks.set_defaults(handler=_gen_tasks)

    embed = subparsers.add_parser("gen-embed", help="embed existing SynthShop tasks in a larger repo")
    embed.add_argument("--tasks", required=True, type=Path)
    embed.add_argument("--tokens", required=True, type=int)
    embed.add_argument("--seed", required=True, type=int)
    embed.add_argument("--out", required=True, type=Path)
    embed.add_argument("--work", required=True, type=Path)
    embed.set_defaults(handler=_gen_embed)

    real = subparsers.add_parser("gen-real", help="generate S1 tasks from a pristine source tree")
    real.add_argument("--src", required=True, type=Path)
    real.add_argument("--seed", required=True, type=int)
    real.add_argument("--out", required=True, type=Path)
    real.add_argument("--work", default=Path("runs/s1/work"), type=Path)
    real.set_defaults(handler=_gen_real)
