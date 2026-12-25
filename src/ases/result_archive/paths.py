"""Select result files and validate portable archive paths."""

import os
from collections.abc import Iterator, Sequence
from pathlib import Path
from unicodedata import normalize

from ases import platform
from ases.paths import windows_filename
from ases.repository import excluded

RESULT_FILES = frozenset({
    "results.jsonl", "ledger.jsonl", "exp.json", "job.json", "events.jsonl",
    "fidelity.json", "tasks.jsonl", "pi-logs.tgz",
})
_PRIVATE_DIRS = frozenset({
    "work", "workdir", "workdirs", "worktree", "worktrees", "workspace", "workspaces", "pristine", "repo", "repos",
    "snapshot", "snapshots", "repo-snapshot", "repo-snapshots", "repo_snapshot", "repo_snapshots",
    "real-src", "gen", "cache", "caches", ".cache", ".pytest_tmp", "scratch", "model", "models",
    ".ssh", ".aws", ".tools",
})
_MODEL_SUFFIXES = frozenset({
    ".bin", ".ckpt", ".ggml", ".gguf", ".h5", ".hdf5", ".model", ".npy", ".npz",
    ".onnx", ".pb", ".pt", ".pth", ".safetensors", ".tflite", ".weights",
})
def private_part(name: str) -> bool:
    lower = name.casefold()
    return excluded(lower) or lower in _PRIVATE_DIRS or lower.startswith(".ases-import-")


def safe_parts(name: str) -> tuple[str, ...]:
    parts = tuple(name.split("/"))
    if any(not windows_filename(part) or private_part(part) for part in parts):
        raise ValueError("Unsafe archive path")
    return parts


def result_name(parts: tuple[str, ...]) -> bool:
    name = parts[-1]
    if "handoffs" in parts[:-1]:
        return (parts.count("handoffs") == 1 and parts[-2] == "handoffs"
                and Path(name).suffix == ".jsonl")
    if "traces" in parts[:-1]:
        return (parts.count("traces") == 1 and parts[-2] == "traces"
                and Path(name).suffix in {".json", ".jsonl"})
    return name in RESULT_FILES or (name.startswith("report.") and Path(name).suffix.casefold() not in _MODEL_SUFFIXES)


def owner(name: str) -> str:
    parts = name.split("/")
    return "/".join(parts[:-2] if parts[-2:-1] == ["handoffs"] else parts[:-1]) or "."


class PathTree:
    """Reject duplicate entries and file/directory conflicts on case-insensitive filesystems too."""

    def __init__(self) -> None:
        self.entries: dict[tuple[str, ...], tuple[tuple[str, ...], bool]] = {}

    def add(self, parts: tuple[str, ...]) -> None:
        folded = tuple(normalize("NFC", part).casefold() for part in parts)
        for length in range(1, len(parts) + 1):
            key = folded[:length]
            entry = (parts[:length], length < len(parts))
            if key in self.entries and (not entry[1] or self.entries[key] != entry):
                raise ValueError("Duplicate or conflicting archive paths")
            self.entries[key] = entry


def source_allowed(path: Path) -> bool:
    return (not any(excluded(part.casefold()) or part.casefold() in {".ssh", ".aws"} for part in path.parts)
            and (not platform.WINDOWS or all(windows_filename(part) for part in path.parts if part != path.anchor))
            and not any(parent.is_symlink() or parent.is_junction() for parent in (path, *path.parents)))


def absolute(path: Path) -> Path:
    # Normalize dot components without following symlinks.
    return Path(os.path.abspath(path))


def _descendants(root: Path) -> Iterator[Path]:
    if not root.is_dir():
        yield root
        return
    for directory, dirs, files in root.walk(on_error=_walk_error):
        dirs[:] = [name for name in dirs if not private_part(name) and not (directory / name).is_junction()]
        for name in files:
            if not private_part(name):
                yield directory / name


def _walk_error(error: OSError) -> None:
    raise error


def discover(sources: Sequence[Path], runs: Path, *, with_logs: bool) -> dict[str, Path]:
    files: dict[str, Path] = {}
    seen: set[Path] = set()
    roots = sorted({absolute(path) for path in sources} or {runs}, key=lambda path: (len(path.parts), path))
    for root in roots:
        if not source_allowed(root):
            continue
        if not root.exists():
            if sources:
                raise ValueError("A selected export path does not exist")
            continue
        if root.is_relative_to(runs):
            base = runs
        elif root.is_dir():
            base = root.parent
        else:
            base = (root.parent.parent if root.parent.name == "handoffs" else root.parent).parent
        for path in _descendants(root):
            parts = path.relative_to(base).parts
            if (path in seen or any(private_part(part) for part in parts) or not result_name(parts)
                    or not source_allowed(path) or not path.is_file()
                    or (path.name == "pi-logs.tgz" and not with_logs)):
                continue
            name = "/".join(parts)
            safe_parts(name)
            if name in files:
                raise ValueError("Selected results have conflicting archive paths")
            files[name] = path
            seen.add(path)
    return files


def referenced_tasks(exp: Path, reference: object, repo: Path, runs: Path) -> Path | None:
    candidates = [exp / "tasks.jsonl"]
    if isinstance(reference, str) and reference and "\0" not in reference:
        path = Path(reference)
        if path.name and path.suffix.casefold() not in _MODEL_SUFFIXES:
            candidates[:0] = [exp / path, path, repo / path]
    for candidate in candidates:
        path = absolute(candidate)
        internal = next((path.relative_to(root) for root in (runs, exp) if path.is_relative_to(root)), None)
        if (source_allowed(path) and (internal is None or not any(private_part(part) for part in internal.parts))
                and path.is_file()):
            return path
    return None
