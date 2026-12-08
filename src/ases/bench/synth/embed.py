"""Embed existing SynthShop tasks in a larger repository of correct helpers."""

from __future__ import annotations

import ast
import json
import shutil
from dataclasses import replace
from pathlib import Path
from random import Random

from ases import tokens

from ..schema import Embedding, Task
from ._filler import _DEFINITION, helper_block
from .generator import _DOMAINS, RepoMeta, _DomainSource
from .tasks import _cache_repo, _clean_repo, _patched_files

_MODULE_TOKENS = 3800
_IGNORE_BASE = shutil.ignore_patterns(
    "__pycache__", ".pytest_cache", ".git", ".env", ".env.*", "_hidden",
)


def _ignore(directory: str, names: list[str]) -> set[str]:
    return _IGNORE_BASE(directory, names) | {name for name in names if (Path(directory) / name).is_symlink()}


def _module_source(subject: str, target: int, offset: int, rng: Random, names: set[str]) -> str:
    module = _DomainSource(subject)
    remaining = target - tokens.estimate(module.source())
    index = 0
    while remaining > 0 or not module.definitions:
        block = helper_block(subject, index, offset, rng).source
        for match in _DEFINITION.finditer(block):
            name = match[1]
            if name in names:
                raise ValueError(f"Duplicate top-level filler name: {name}")
            names.add(name)
        module.definitions.append(block)
        module.uses_dataclass |= block.startswith("@dataclass")
        remaining -= tokens.estimate(block + "\n\n")
        index += 1
    return module.source()


def _extend(base: Path, repo: Path, target: int, seed: int) -> None:
    shutil.copytree(base, repo, ignore=_ignore)
    manifest = repo / ".synth_meta.json"
    meta = RepoMeta(**json.loads(manifest.read_text(encoding="utf-8")))
    names: set[str] = set()
    files = {}
    for path in sorted(repo.rglob("*.py")):
        source = path.read_text(encoding="utf-8")
        rel = path.relative_to(repo)
        files[rel.as_posix()] = tokens.estimate(source)
        names.update(node.name for node in ast.parse(source).body
                     if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)))
    actual = sum(files.values())
    rng = Random(seed)
    number = 1

    def write(rel: str, source: str) -> int:
        (repo / rel).write_text(source, encoding="utf-8", newline="\n")
        files[rel] = tokens.estimate(source)
        return files[rel]

    while actual < target:
        package = f"ext_{number:02d}"
        prefix = f"shop/{package}"
        (repo / prefix).mkdir()
        modules = []
        for offset, (module, subject) in enumerate(_DOMAINS.items()):
            if actual >= target:
                break
            source = _module_source(f"{subject}_{package}", min(_MODULE_TOKENS, target - actual),
                                    offset, rng, names)
            actual += write(f"{prefix}/{module}.py", source)
            modules.append(module)
        imports = "\n".join(f"from . import {module}" for module in modules)
        actual += write(f"{prefix}/__init__.py", f'"""Additional SynthShop business rules."""\n\n{imports}\n')
        meta.modules.extend([package, *(f"{package}.{module}" for module in modules)])
        number += 1

    if not 0.95 * target <= actual <= 1.05 * target:
        raise ValueError(f"Cannot embed {actual:,} source tokens within 5% of {target:,}")
    meta.target_tokens, meta.actual_tokens, meta.files = target, actual, files
    manifest.write_text(json.dumps(meta.to_dict(), sort_keys=True, separators=(",", ":")) + "\n",
                        encoding="utf-8", newline="\n")


def embedded_repo(work_dir: Path, base_seed: int, target: int, embedding: Embedding, *, edits: bool = False) -> Path:
    if target <= 0:
        raise ValueError("Embedding target must be positive")
    base_tokens, seed = embedding.base_tokens, embedding.seed
    variant = "-edit" if edits else ""
    cached = work_dir / "repos" / f"{base_seed}-{base_tokens}-embed-{seed}-{target}{variant}"

    def generate(repo: Path) -> None:
        _extend(_clean_repo(work_dir, base_seed, base_tokens), repo, target, seed)
        if edits:
            from .edit_tasks import add_edit_sources

            add_edit_sources(repo, base_seed)

    return _cache_repo(cached, generate)


def embed_tasks(tasks: list[Task], target: int, seed: int, work_dir: Path) -> list[Task]:
    if not tasks or any(task.embedding is not None for task in tasks):
        raise ValueError("gen-embed requires a nonempty set of base tasks")
    repos: dict[tuple[int, int], Path] = {}
    embedded = []
    for task in tasks:
        embedding = Embedding(task.repo_tokens, seed)
        key = task.repo_seed, task.repo_tokens
        if key not in repos:
            repos[key] = embedded_repo(work_dir, task.repo_seed, target, embedding)
        _patched_files(task, repos[key], include_reference=True)
        embedded.append(replace(task, repo_tokens=target, embedding=embedding))
    return embedded
