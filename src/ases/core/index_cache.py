"""Persist the standalone index for the current working tree and window."""

import hashlib
import json
import os
import subprocess
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory

from ases.core import orchestrator
from ases.gateway.client import LLMClient
from ases.index import codegraph, partition
from ases.knowledge import IndexProfile, KnowledgeGraph
from ases.knowledge.sources import source_paths as knowledge_paths
from ases.knowledge.tree import KnowledgeTree, digest as knowledge_digest
from ases.knowledge.view import KnowledgeView
from ases.models import LOCAL_MODELS
from ases.paths import repo_relative
from ases.platform import atomic_replace, run_git
from ases.repository import excluded

_VERSION = 2
_KNOWLEDGE_VERSION = 3
_EXCLUDED = {".ases", ".git", "__pycache__", LOCAL_MODELS}


def _tracked_files(root: Path) -> set[Path] | None:
    try:
        result = run_git("ls-files", "-z", "--cached", "--", ".", cwd=root,
                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    except FileNotFoundError:
        return None
    if result.returncode:
        return None
    return {root / path for name in result.stdout.split(b"\0") if (path := repo_relative(os.fsdecode(name))) is not None}


def _tree(root: Path, state_dir: Path, omit: tuple[Path, ...] = ()) -> tuple[str, list[Path]]:
    sources = list(codegraph.source_paths(root))
    tracked = _tracked_files(root)
    if tracked is not None:
        tracked = {path for path in tracked if path.suffix != ".java"}
        tracked.update(path for path in sources if path.suffix == ".java")
    digest = hashlib.sha256()
    hashed: set[Path] = set()
    nested_state = state_dir != root and state_dir.is_relative_to(root)
    for path in sorted(sources if tracked is None else tracked, key=Path.as_posix):
        rel = path.relative_to(root)
        if any(part in _EXCLUDED or excluded(part) for part in rel.parts):
            continue
        if path in omit or nested_state and path.is_relative_to(state_dir):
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


def _knowledge_tree(root: Path, omit: tuple[Path, ...]) -> tuple[str, set[str]]:
    digest = hashlib.sha256()
    files = set()
    for path in knowledge_paths(root, omit=omit):
        rel = path.relative_to(root).as_posix()
        try:
            with path.open("rb") as file:
                content = hashlib.file_digest(file, "sha256").digest()
        except FileNotFoundError:
            continue
        name = os.fsencode(rel)
        digest.update(len(name).to_bytes(8, "big") + name + content)
        files.add(rel)
    return digest.hexdigest(), files


def _read_knowledge(path: Path, root: Path, window: int, halo_tokens: int, summarize: bool,
                    omit: tuple[Path, ...], summary_cache: Path | None,
                    sources: set[str] | None = None) -> orchestrator.Index | None:
    try:
        if path.is_symlink():
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
        if (data["version"] != _KNOWLEDGE_VERSION or data["profile"] != "knowledge"
                or data["window"] != window or data["halo_tokens"] != halo_tokens or data["summarize"] != summarize):
            return None
        code = codegraph.CodeGraph.from_json(data["code"])
        if "__init__.py" in data["knowledge"]["files"] and code.root.name != root.name:
            return None
        code.root = root
        graph = KnowledgeGraph.from_data(code, data["knowledge"])
        if sources is not None and (not graph.files.keys() <= sources
                                    or any(symbol.file not in sources for symbol in code.symbols.values())):
            return None
        tree = KnowledgeTree.from_data(data["tree"])
        regions = [partition.Region(**region) for region in data["regions"]]
        budgets = orchestrator.Budgets.for_window(window)
        view = KnowledgeView(graph, tree, regions, budgets.region_cap, data["halos"],
                             halo_tokens=halo_tokens, omit=omit, summarize=summarize, summary_cache=summary_cache)
        return orchestrator.Index(code, tree.render(budgets.map_max), regions, budgets, view)
    except (FileNotFoundError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
        return None


def _write_json(path: Path, data: object) -> None:
    with TemporaryDirectory(dir=path.parent) as temp:
        staged = Path(temp) / "index.json"
        with staged.open("w", encoding="utf-8", newline="\n") as stream:
            json.dump(data, stream)
        atomic_replace(staged, path)


def _load_knowledge(root: Path, state_dir: Path, run_id: str, window: int,
                    halo_tokens: int, summaries: bool, llm: LLMClient | None,
                    omit: tuple[Path, ...]) -> orchestrator.Index:
    root, state_dir = root.resolve(), state_dir.resolve()
    cache = state_dir / "knowledge-index"
    if state_dir == root:
        omit = (*omit, cache, root / "sessions", root / "pi")
    elif state_dir.is_relative_to(root):
        omit = (*omit, state_dir)
    tree_hash, sources = _knowledge_tree(root, omit)
    options = (_KNOWLEDGE_VERSION, window, halo_tokens, summaries)
    package = root.name if "__init__.py" in sources else ""
    path = cache / knowledge_digest("knowledge", tree_hash, package, *options)
    latest = cache / ("latest-" + knowledge_digest(str(root), *options))
    summary_cache = cache / "summaries" if summaries else None
    cached = _read_knowledge(path, root, window, halo_tokens, summaries, omit, summary_cache, sources)
    if cached is None:
        previous = None
        try:
            prior = json.loads(latest.read_text(encoding="utf-8")) if not latest.is_symlink() else ""
        except (FileNotFoundError, ValueError):
            prior = ""
        if isinstance(prior, str) and len(prior) == 64 and all(char in "0123456789abcdef" for char in prior):
            previous = _read_knowledge(cache / prior, root, window, halo_tokens, summaries, omit, summary_cache)
        cached = orchestrator.build_index(root, llm=llm, run_id=run_id, window=window, profile="knowledge",
                                          halo_tokens=halo_tokens, summaries=summaries, previous=previous,
                                          cards_dir=summary_cache, omit=omit)
        if _knowledge_tree(root, omit)[0] != tree_hash:
            return cached
        view = cached.knowledge
        assert view is not None
        cache.mkdir(parents=True, exist_ok=True)
        _write_json(path, {"version": _KNOWLEDGE_VERSION, "profile": "knowledge", "window": window,
                           "halo_tokens": halo_tokens, "summarize": summaries, "code": cached.graph.to_json(),
                           "knowledge": view.graph.to_data(), "tree": view.tree.to_data(), "halos": view.halos,
                           "regions": [asdict(region) for region in cached.regions]})
    _write_json(latest, path.name)
    return cached


def load_or_build(root: Path, state_dir: Path, *, run_id: str, window: int,
                  profile: IndexProfile = "code", halo_tokens: int = 0,
                  summaries: bool = False, llm: LLMClient | None = None,
                  omit: tuple[Path, ...] = (), trace: object | None = None,
                  trigger: str = "solve") -> orchestrator.Index:
    if profile == "knowledge":
        index = _load_knowledge(root, state_dir, run_id, window, halo_tokens, summaries, llm, omit)
        orchestrator.trace_index(trace, index, event="index_build", trigger=trigger, window=window)
        return index
    if profile != "code":
        raise ValueError("Unknown index profile")
    if state_dir != root and state_dir.is_relative_to(root):
        omit = (*omit, state_dir)
    digest, sources = _tree(root, state_dir, omit)
    path = state_dir / "index" / digest
    cached = _read_index(path, root, window, sources)
    status = "index_build"
    if cached is None:
        index = orchestrator.build_index(root, llm=None, run_id=run_id, window=window, paths=sources, omit=omit)
        if _tree(root, state_dir, omit)[0] != digest:
            orchestrator.trace_index(trace, index, event="index_build", trigger="tree_changed", window=window)
            return index
    else:
        index, changed_window = cached
        index.omit = omit
        if not changed_window:
            orchestrator.trace_index(trace, index, event="index_cache_hit", trigger=trigger, window=window)
            return index
        status = "index_rebuild"
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {"version": _VERSION, "window": window, "graph": index.graph.to_json(), "repo_map": index.repo_map,
            "regions": [asdict(region) for region in index.regions]}
    with TemporaryDirectory(dir=path.parent) as temp:
        staged = Path(temp) / "index.json"
        staged.write_text(json.dumps(data), encoding="utf-8", newline="\n")
        atomic_replace(staged, path)
    orchestrator.trace_index(trace, index, event=status, trigger=trigger, window=window)
    return index
