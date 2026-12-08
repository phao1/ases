"""Argument registration for benchmark generation."""

from __future__ import annotations

import argparse
from pathlib import Path

from .schema import read_tasks, write_jsonl
from .synth.embed import embed_tasks
from .synth.generator import generate
from .synth.tasks import make_tasks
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


def register(subparsers: argparse._SubParsersAction) -> None:
    bench = subparsers.add_parser("bench", help="generate benchmark task suites")
    commands = bench.add_subparsers(dest="bench_command", required=True)
    docs = commands.add_parser("gen-synthdocs", help="generate read-only SynthDocs tasks")
    docs.add_argument("--suite", choices=SUITES, default="dev")
    docs.add_argument("--seed", type=int, help="first repository seed (cross uses four successive seeds)")
    docs.add_argument("--tokens", default="150k", help="token target per repo or preset: " + ", ".join(PRESETS))
    docs.add_argument("--out", type=Path, help="output JSONL path or directory")
    docs.set_defaults(handler=_gen_synthdocs)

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
