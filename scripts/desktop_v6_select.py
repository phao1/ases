"""Preselect one public S0 task from source geometry, without running a solver."""

from __future__ import annotations

from collections import Counter
from hashlib import sha256
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory

from ases import config, tokens
from ases.bench.fidelity_code import _patch_locations, truth_items
from ases.bench.schema import Task, read_tasks, write_jsonl
from ases.bench.synth import tasks as synth
from ases.core.orchestrator import Index, build_index

_DEV = 2002
_REPLICA = 60022002
_TARGET = 900_000


def _candidates(stage: str, work: Path) -> list[Task]:
    if stage == "replicate":
        # The S0 generator uses a separate RNG for audits. No need to generate
        # editing tasks, execute numeric solutions, or access a formal seed.
        seed = _REPLICA
        project = synth._build_repo(seed, _TARGET)
        synth._clean_repo(work, seed, _TARGET, project=project)
        pool = synth._audit_tasks(seed, _TARGET, project, Random(seed * 7919 + 6))
    else:
        seed = _DEV
        pool = read_tasks(config.REPO_ROOT / "bench/data/s0-900k/dev.jsonl")
    kind = "T2" if stage == "guard" else "T6"
    return sorted((t for t in pool if t.type == kind and t.repo_seed == seed and t.repo_tokens == _TARGET
                   and t.tools_mode == "readonly" and not t.repo and not t.embedding
                   and (t.k == 5 if kind == "T6" else not t.meta.get("patch"))), key=lambda t: t.id)


def _geometry(task: Task, idx: Index) -> dict:
    # Estimate the union of the primary lines. This is neither the minimum
    # required context nor the amount actually delivered to a model.
    root = idx.graph.root
    facts = truth_items(task, idx.graph)
    expected = task.k + (task.type == "T2")
    if not facts or len(facts) != expected or len({fact.item for fact in facts}) != expected:
        raise ValueError("incomplete_truth")
    if task.type == "T6":
        changed = Counter(addr for addr, _ in _patch_locations(task, root))
        if changed != Counter(f.primary for f in facts) or len(task.meta.get("violations", ())) != expected:
            raise ValueError("unmatched_mutations")
    owners = {}
    for region in idx.regions:
        for path in region.files:
            if path in owners:
                raise ValueError("overlapping_regions")
            owners[path] = region.id
    hits = Counter()
    files: dict[str, list[str]] = {}
    lines: set[tuple[str, int]] = set()
    for fact in facts:
        address = fact.primary
        path, first, last = address.location, address.start, address.end
        if path not in owners:
            raise ValueError("unmapped_truth")
        if path not in files:
            files[path] = (root / path).read_text(encoding="utf-8").splitlines(keepends=True)
        if first is None or last is None or not 1 <= first <= last <= len(files[path]):
            raise ValueError("invalid_truth_range")
        hits[owners[path]] += 1
        lines.update((path, n) for n in range(first, last + 1))
    primary = tokens.estimate("".join(files[path][n - 1] for path, n in sorted(lines)))
    return dict(regions=len(idx.regions), evidence_regions=len(hits), evidence_items=len(facts),
                max_region_items=max(hits.values()), unique_source_estimate=sum(r.tokens for r in idx.regions),
                primary_estimate=primary)


def _choose(stage: str, work: Path) -> tuple[Task, dict]:
    best = None
    guard_index = None
    for n, task in enumerate(_candidates(stage, work)):
        # Numeric controls all read the identical unpatched public checkout.
        # Every audit has its own mutations, so must be indexed after applying them.
        if guard_index is None:
            checkout = synth.prepare_workdir(task, work / str(n))
            idx = build_index(checkout, llm=None, run_id="offline", window=200_000, profile="knowledge")
            if stage == "guard":
                guard_index = idx
        else:
            idx = guard_index
        geometry = _geometry(task, idx)
        if not 2 <= geometry["regions"] <= 12:
            continue
        spread = geometry["evidence_regions"]
        if stage == "guard":
            if spread == 1:
                return task, geometry
        elif spread >= 2 and (best is None or spread > best[1]["evidence_regions"]):
            best = task, geometry
            if spread == geometry["evidence_items"]:
                break
    if best is None:
        raise ValueError("no_eligible_task")
    return best


def select(stage: str, folder: Path) -> dict:
    """Write only the selected task. Keep grader data local and out of the receipt."""
    if stage not in ("probe", "replicate", "guard"):
        raise ValueError("invalid_stage")
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / "tasks.jsonl"
    with TemporaryDirectory(dir=folder) as temp:
        task, geometry = _choose(stage, Path(temp))
        staged = Path(temp) / target.name
        write_jsonl(staged, [task])
        data = staged.read_bytes()
        if target.is_symlink() or target.exists() and target.read_bytes() != data:
            raise ValueError("tasks_drift")
        if not target.exists():
            staged.rename(target)
    return dict(stage=stage, task_id=task.id, seed=task.repo_seed, kind=task.type,
                tasks_sha256=sha256(data).hexdigest(), **geometry)
