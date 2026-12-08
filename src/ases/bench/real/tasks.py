"""Build the S1 task set from test-detectable, localized mutations."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from itertools import combinations
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory
from typing import Literal

from ases.platform import atomic_replace
from ases.tokens import estimate

from .._patches import Patch, apply_patches
from ..schema import Task
from . import Profile, copy_tree, identify, python_files, tree_sha256
from .mutations import Mutation, candidates
from .suite import SuiteResult, failure_report, run_suite

RealTaskType = Literal["R6", "R4"]
_TASK_TYPES: tuple[RealTaskType, ...] = ("R6", "R4")


@dataclass
class Generation:
    tasks: list[Task]
    catalogue_size: int
    tried: int = 0
    kept: int = 0
    cache_hits: int = 0


@dataclass(frozen=True)
class _Killed:
    mutation: Mutation
    failures: dict[str, list[str]]


@contextmanager
def _checkout(source: Path, work: Path, patches: list[Patch]) -> Iterator[Path]:
    with TemporaryDirectory(prefix="checkout-", dir=work) as tmp:
        root = Path(tmp) / "repo"
        copy_tree(source, root)
        apply_patches(root, patches, label="S1 mutation")
        yield root


def _mutant_suite(source: Path, work: Path, profile: Profile, patches: list[Patch]) -> SuiteResult:
    with _checkout(source, work, patches) as root:
        for patch in patches:
            file = root / patch["file"]
            try:
                compile(file.read_bytes(), patch["file"], "exec")
            except SyntaxError:
                return SuiteResult({}, "Mutation did not compile.")
        return run_suite(root, profile)


def _killed(mutations: list[Mutation], source: Path, work: Path, profile: Profile, *,
            tree_sha: str, baseline: list[str], generation: Generation) -> Iterator[_Killed]:
    cache_dir = work / "kill-v1" / tree_sha
    cache_dir.mkdir(parents=True, exist_ok=True)
    kept_functions: set[str] = set()
    for mutation in mutations:
        if mutation.function in kept_functions:
            continue
        generation.tried += 1
        patch_sha = hashlib.sha256(json.dumps(mutation.patch, sort_keys=True).encode()).hexdigest()
        path = cache_dir / f"{patch_sha}.json"
        cached = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
        if cached.get("baseline_failures") == baseline:
            result = SuiteResult(**cached["result"])
            generation.cache_hits += 1
        else:
            result = _mutant_suite(source, work, profile, [mutation.patch])
            with TemporaryDirectory(prefix=".writing-", dir=cache_dir) as temp:
                staged = Path(temp) / path.name
                staged.write_text(json.dumps({"baseline_failures": baseline, "result": asdict(result)},
                                             ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8", newline="\n")
                atomic_replace(staged, path)
        failures = result.regressions(baseline)
        if not result.problem and 1 <= len(failures) <= 15:
            generation.kept += 1
            kept_functions.add(mutation.function)
            yield _Killed(mutation, failures)


def _groups(pool: list[_Killed], killed: Iterator[_Killed], size: int) -> Iterator[tuple[_Killed, ...]]:
    yield from combinations(pool, size)
    for candidate in killed:
        groups = combinations(pool, size - 1)
        pool.append(candidate)
        for group in groups:
            yield (*group, candidate)


def _prompt(profile: Profile, task_type: RealTaskType) -> str:
    pkg = profile.name
    if task_type == "R4":
        return (f"The test suite of {pkg} fails as below after some functions in package `{pkg}` "
                "were changed. Fix the package so the suite passes again. Do not modify anything "
                f"under `test/`. Run the tests with `PYTHONPATH=. python {' '.join(profile.test_args)}`.")
    return (
        f"The test suite of {pkg} (the repository in the working directory) fails as below after some "
        f"functions in package `{pkg}` were changed. You cannot run code. Find every changed function. "
        "Finish with a final line `ANSWER=<comma-separated dotted names>`, e.g. "
        f"`ANSWER={pkg}.utils.column_width, {pkg}.parsers.rst.states.Body.enumerator`."
    )


def make_tasks(source: Path, seed: int, work: Path) -> Generation:
    source, work = source.resolve(), work.resolve()
    if work.is_relative_to(source):
        raise ValueError("Real task work directory must be outside the pristine source tree")
    profile = identify(source)
    repo = {"kind": "real", "name": profile.name, "version": profile.version,
            "tree_sha256": tree_sha256(source)}
    repo_tokens = sum(estimate(path.read_text(encoding="utf-8"))
                      for path in python_files(source, profile.name))
    work.mkdir(parents=True, exist_ok=True)
    with _checkout(source, work, []) as root:
        clean = run_suite(root, profile)
    if clean.problem:
        raise ValueError(f"Could not establish the baseline for {source}: {clean.problem}")
    baseline = sorted(clean.failures)

    catalogue = candidates(source, profile.name)
    Random(seed).shuffle(catalogue)
    generation = Generation([], len(catalogue))
    killed = _killed(catalogue, source, work, profile, tree_sha=repo["tree_sha256"],
                     baseline=baseline, generation=generation)
    pool: list[_Killed] = []
    rejected: set[tuple[str, ...]] = set()
    # Fill the largest groups first, where using distinct modules is most restrictive.
    for size in (3, 2, 1):
        for task_type in _TASK_TYPES:
            for number in range(1, 5):
                task_id = f"s1-{profile.name}-{task_type.lower()}-k{size}-{number:02}"
                for group in _groups(pool, killed, size):
                    changes = [item.mutation for item in group]
                    if len({mutation.module for mutation in changes}) != size:
                        continue
                    functions = tuple(sorted(mutation.function for mutation in changes))
                    if functions in rejected:
                        continue
                    patches = [mutation.patch for mutation in changes]
                    failures = group[0].failures
                    if size > 1:
                        combined = _mutant_suite(source, work, profile, patches)
                        failures = combined.regressions(baseline)
                        if combined.problem or not all(failures.keys() & item.failures.keys()
                                                       for item in group):
                            rejected.add(functions)
                            continue
                    break
                else:
                    raise ValueError(f"Not enough compatible mutations for {task_id} "
                                     f"after trying {generation.tried} candidates and keeping {generation.kept}")
                for item in group:
                    pool.remove(item)

                meta = {"patch": patches, "baseline_failures": baseline, "failing_tests": sorted(failures),
                        "mutations": [mutation.metadata() for mutation in changes]}
                if task_type == "R6":
                    meta["violations"] = list(functions)
                else:
                    reference = [Patch(file=patch["file"], old=patch["new"], new=patch["old"])
                                 for patch in reversed(patches)]
                    with _checkout(source, work, patches) as root:
                        apply_patches(root, reference, label=f"{task_id} reference")
                        repaired = run_suite(root, profile)
                    if repaired.problem or repaired.regressions(baseline):
                        raise ValueError(f"Reference patch failed for {task_id}: "
                                         f"{repaired.problem or failure_report(repaired.regressions(baseline))}")
                    meta["reference_patch"] = reference
                generation.tasks.append(Task(
                    id=task_id, type=task_type, k=size, repo_seed=seed, repo_tokens=repo_tokens,
                    prompt=f"{_prompt(profile, task_type)}\n\n{failure_report(failures)}",
                    tools_mode="readonly" if task_type == "R6" else "full", meta=meta, repo=repo,
                ))
    generation.tasks.sort(key=lambda task: (task.k, task.type != "R6", task.id))
    return generation
