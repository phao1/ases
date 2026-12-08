"""Load and validate the pre-registered settings for formal ECC acceptance."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from hashlib import sha256
from math import isfinite
from pathlib import Path
from types import MappingProxyType
from typing import cast, get_args

from .schema import TaskType

Comparison = tuple[str, str]


@dataclass(frozen=True)
class Protocol:
    name: str
    small_window: int
    big_window: int
    repo_tokens: int
    seeds: tuple[int, ...]
    task_types: tuple[TaskType, ...]
    reps: int
    groups: tuple[str, ...]
    primary: tuple[Comparison, ...]
    secondary: tuple[Comparison, ...]
    epsilon: float
    confidence: float
    n_boot: int
    bootstrap_seed: int
    min_pairs: int
    max_infra_fraction: float
    budget_usd: float
    task_sha256: Mapping[str, str]
    code_commit: str
    path: Path
    sha256: str


def _field[T](data: dict, name: str, kind: type[T]) -> T:
    value = data.get(name)
    if type(value) is not kind:
        raise ValueError(f"{name} must be of type {kind.__name__}")
    return value


def _array[T](data: dict, name: str, kind: type[T]) -> tuple[T, ...]:
    values = _field(data, name, list)
    if any(type(value) is not kind for value in values):
        raise ValueError(f"{name} must contain only {kind.__name__} values")
    return tuple(values)


def _number(data: dict, name: str) -> float:
    value = data.get(name)
    if type(value) in (int, float):
        try:
            if isfinite(value):
                return float(value)
        except OverflowError:
            pass
    raise ValueError(f"{name} must be a finite number")


def _comparisons(data: dict, name: str, groups: tuple[str, ...]) -> tuple[Comparison, ...]:
    pairs = []
    for pair in _array(data, name, list):
        if len(pair) != 2 or any(group not in groups for group in pair):
            raise ValueError(f"{name} must contain pairs of groups from groups")
        first, second = pair
        pairs.append((first, second))
    return tuple(pairs)


def load_protocol(path: Path) -> Protocol:
    return parse_protocol(path, path.read_bytes())


def parse_protocol(path: Path, raw: bytes) -> Protocol:
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise ValueError(f"Invalid protocol JSON in {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("The protocol must be a JSON object")

    small, big = _field(data, "small_window", int), _field(data, "big_window", int)
    seeds = _array(data, "seeds", int)
    task_types = _array(data, "task_types", str)
    reps = _field(data, "reps", int)
    groups = _array(data, "groups", str)
    epsilon = _number(data, "epsilon")
    confidence = _number(data, "confidence")
    n_boot = _field(data, "n_boot", int)
    min_pairs = _field(data, "min_pairs", int)
    max_infra = _number(data, "max_infra_fraction")
    task_hashes = _field(data, "task_sha256", dict)

    if not 0 < small < big:
        raise ValueError("Windows must satisfy 0 < small_window < big_window")
    if len(seeds) < 3 or len(set(seeds)) != len(seeds):
        raise ValueError("seeds must contain at least three distinct seeds with no duplicates")
    if set(task_types).difference(get_args(TaskType)):
        raise ValueError("task_types must be selected from the schema task types")
    if reps < 1:
        raise ValueError("reps must be at least 1")
    if not 0 < epsilon < 0.5:
        raise ValueError("epsilon must be between 0 and 0.5 (exclusive)")
    if not 0.5 < confidence < 1:
        raise ValueError("confidence must be between 0.5 and 1 (exclusive)")
    if n_boot < 1000:
        raise ValueError("n_boot must be at least 1000")
    if min_pairs < 10:
        raise ValueError("min_pairs must be at least 10")
    if not 0 <= max_infra < 1:
        raise ValueError("max_infra_fraction must be at least 0 and less than 1")
    if any(not isinstance(digest, str) for digest in task_hashes.values()):
        raise ValueError("task_sha256 must map seed strings to digest strings")

    return Protocol(
        name=_field(data, "name", str), small_window=small, big_window=big,
        repo_tokens=_field(data, "repo_tokens", int), seeds=seeds,
        task_types=cast(tuple[TaskType, ...], task_types), reps=reps, groups=groups,
        primary=_comparisons(data, "primary", groups), secondary=_comparisons(data, "secondary", groups),
        epsilon=epsilon, confidence=confidence, n_boot=n_boot,
        bootstrap_seed=_field(data, "bootstrap_seed", int), min_pairs=min_pairs,
        max_infra_fraction=max_infra, budget_usd=_number(data, "budget_usd"),
        task_sha256=MappingProxyType(task_hashes), code_commit=_field(data, "code_commit", str),
        path=path, sha256=sha256(raw).hexdigest(),
    )


def exp_dir(root: Path, seed: int) -> Path:
    return root / f"seed-{seed}"
