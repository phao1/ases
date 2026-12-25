"""Offline E2 paired structural diagnostics on the starting checkouts of SynthShop tasks."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from ases.core.orchestrator import Budgets
from ases.core.partition_controls import metrics
from ases.index import codegraph, partition
from ases.knowledge import IndexProfile
from ases.knowledge.graph import build as build_graph
from ases.platform import rmtree

from .schema import Task, read_tasks
from .synth.tasks import prepare_workdir

_MODES = ("static", *partition.CONTROL_MODES)
_TYPES = {"T1", "T2", "T3", "T4", "T6"}


def _evidence(task: Task) -> set[str]:
    # Evidence is read only after planning all arms. No answer or test text enters placement.
    files = set(task.meta.get("chain", {}).get("files", []))
    for source in ("patch", "call_sites", "reference_patch"):
        files.update(row["file"] for row in task.meta.get(source, []))
    return files


def _placements(root: Path, cap: int, profile: IndexProfile) -> dict[str, tuple[dict, dict[str, str]]]:
    graph = build_graph(root) if profile == "knowledge" else codegraph.build(root)
    placements = {"static": partition.regions(graph, cap)}
    placements.update({mode: partition.control_regions(graph.files, cap, mode)
                       for mode in partition.CONTROL_MODES})
    return {mode: (metrics(graph, regions, mode), {p: r.id for r in regions for p in r.files})
            for mode, regions in placements.items()}


def _measure(task: Task, placements: dict[str, tuple[dict, dict[str, str]]]) -> dict:
    evidence = _evidence(task)
    arms = {}
    for mode, (statistics, owners) in placements.items():
        occupied = len({owners[p] for p in evidence}) if evidence and evidence <= owners.keys() else None
        arms[mode] = {**statistics, "evidence_regions": occupied}
    return {"task_id": task.id, "type": task.type, "evidence_files": len(evidence), "arms": arms}


def _summary(rows: list[dict], mode: str) -> dict:
    arms = [row["arms"][mode] for row in rows]
    weights = sum(arm["edge_weight"] for arm in arms)
    observed = [arm["evidence_regions"] for arm in arms if arm["evidence_regions"] is not None]
    split = sum(count > 1 for count in observed)
    return {"region_counts": sorted({arm["regions"] for arm in arms}),
            "cut_ratio": sum(arm["cut_weight"] for arm in arms) / weights if weights else None,
            "mean_evidence_regions": sum(observed) / len(observed) if observed else None,
            "evidence_observed": len(observed), "evidence_crossed": split,
            "evidence_cross_rate": split / len(observed) if observed else None}


def audit(tasks: list[Task], window: int, profile: IndexProfile = "code") -> dict:
    if window < 1 or not tasks:
        raise ValueError("Partition audit needs a positive window and at least one task")
    if any(t.type not in _TYPES or (t.repo or {}).get("kind") not in (None, "synth-edit") for t in tasks):
        raise ValueError("Partition audit supports SynthShop tasks only")
    cap = Budgets.for_window(window).region_cap
    rows = []
    # Reuse only consecutive identical starting trees, e.g. the eight T3 prompts.
    previous = None
    with TemporaryDirectory(prefix="ases-partition-") as temp:
        for task in tasks:
            key = (task.repo_seed, task.repo_tokens, task.embedding, task.repo, task.meta.get("patch", []))
            if key != previous:
                root = prepare_workdir(task, Path(temp) / "checkout")
                placements = _placements(root, cap, profile)
                rmtree(root)
                previous = key
            rows.append(_measure(task, placements))
    return {"index_profile": profile, "window": window, "region_cap": cap, "tasks": len(rows),
            "summary": {mode: _summary(rows, mode) for mode in _MODES}, "rows": rows}


def _run(args: argparse.Namespace) -> None:
    tasks = read_tasks(args.tasks)
    if args.only_types:
        selected = {name.strip() for name in args.only_types.split(",")}
        if not selected <= {task.type for task in tasks}:
            raise ValueError("Requested task types are missing from the suite")
        tasks = [task for task in tasks if task.type in selected]
    print(json.dumps(audit(tasks, args.window, args.index_profile), sort_keys=True, indent=2))


def register(subparsers: argparse._SubParsersAction) -> None:
    command = subparsers.add_parser("partition-audit", help="compare three placements on SynthShop without an LLM")
    command.add_argument("--tasks", type=Path, required=True)
    command.add_argument("--only-types", help="comma-separated task types")
    command.add_argument("--index-profile", choices=("code", "knowledge"), default="code")
    command.add_argument("--window", type=int, default=200_000)
    command.set_defaults(handler=_run)
