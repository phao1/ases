"""Persist the standalone index for the current working tree and window."""

import hashlib
import json
import os
import subprocess
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory

from ases.core import orchestrator
from ases.index import codegraph, partition

_VERSION = 1
_EXCLUDED = {".ases", ".git", "__pycache__"}


def _tracked_files(root: Path) -> set[Path] | None:
    try:
        result = subprocess.run(["git", "ls-files", "-z", "--cached", "--", "."], cwd=root,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    except FileNotFoundError:
        return None
    if result.returncode:
        return None
    return {root / os.fsdecode(name) for name in result.stdout.split(b"\0") if name}


def _tree(root: Path, state_dir: Path) -> tuple[str, list[Path]]:
    sources = list(codegraph.source_paths(root))
    tracked = _tracked_files(root)
    digest = hashlib.sha256()
    hashed: set[Path] = set()
    nested_state = state_dir != root and state_dir.is_relative_to(root)
    for path in sorted(sources if tracked is None else tracked):
        rel = path.relative_to(root)
        if any(part in _EXCLUDED or part == ".env" or part.startswith(".env.") for part in rel.parts):
            continue
        if nested_state and path.is_relative_to(state_dir):
            continue
        if path.resolve() != path or not path.is_file():
            continue
        try:
            with path.open("rb") as file:
                content = hashlib.file_digest(file, "sha256").digest()
        except FileNotFoundError:
            continue
        name = os.fsencode(rel.as_posix())
        digest.update(len(name).to_bytes(8, "big") + name + content)
        hashed.add(path)
    return digest.hexdigest(), [path for path in sources if path in hashed]


def _read_index(path: Path, root: Path, window: int, sources: list[Path]) -> tuple[orchestrator.Index, bool] | None:
    try:
        if path.resolve() != path:
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
        if data["version"] != _VERSION:
            return None
        graph = codegraph.CodeGraph.from_json(data["graph"])
        if root / "__init__.py" in sources and graph.root.name != root.name:
            return None
        files = {source.relative_to(root).as_posix() for source in sources}
        if graph.files.keys() != files or any(symbol.file not in files for symbol in graph.symbols.values()):
            return None
        graph.root = root
        if data["window"] != window:
            return orchestrator.index_for_window(graph, window), True
        regions = [partition.Region(**region) for region in data["regions"]]
        if any(file not in files for region in regions for file in region.files) or not isinstance(data["repo_map"], str):
            return None
        index = orchestrator.Index(graph, data["repo_map"], regions, orchestrator.Budgets.for_window(window))
        return index, False
    except (FileNotFoundError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
        return None


def load_or_build(root: Path, state_dir: Path, *, run_id: str, window: int) -> orchestrator.Index:
    digest, sources = _tree(root, state_dir)
    path = state_dir / "index" / digest
    cached = _read_index(path, root, window, sources)
    if cached is None:
        index = orchestrator.build_index(root, llm=None, run_id=run_id, window=window, paths=sources)
        if _tree(root, state_dir)[0] != digest:
            return index
    else:
        index, changed_window = cached
        if not changed_window:
            return index
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {"version": _VERSION, "window": window, "graph": index.graph.to_json(), "repo_map": index.repo_map,
            "regions": [asdict(region) for region in index.regions]}
    with TemporaryDirectory(dir=path.parent) as temp:
        staged = Path(temp) / "index.json"
        staged.write_text(json.dumps(data), encoding="utf-8")
        staged.replace(path)
    return index
