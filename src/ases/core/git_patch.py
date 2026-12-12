"""Expose files created by edit tools to the platform's plain git diff."""

import os
from collections.abc import Collection
from pathlib import Path

from ases.platform import run_git

# Build outputs a shell command may leave behind when the task repository does not ignore them.
# Files the agent creates explicitly (Write) are always kept; only shell-created files are filtered.
_BUILD_DIRS = frozenset({b"target", b"build", b"dist", b"out", b"bin", b".gradle", b".m2", b".idea", b"node_modules"})
_BINARY_SUFFIXES = (b".class", b".jar", b".war", b".pyc", b".pyo", b".o", b".so", b".dll", b".exe", b".a")


def _build_output(path: bytes) -> bool:
    parts = path.split(b"/")
    return any(part in _BUILD_DIRS for part in parts[:-1]) or path.lower().endswith(_BINARY_SUFFIXES)


def initial_paths(workdir: Path) -> set[bytes] | None:
    # Include ignored files in the snapshot in case a tool later changes the ignore rules.
    try:
        result = run_git("ls-files", "-z", "--cached", "--others", "--", ".", cwd=workdir, capture_output=True)
    except FileNotFoundError:
        return None
    return set(result.stdout.split(b"\0")) if result.returncode == 0 else None


def include_created(workdir: Path, before: set[bytes] | None, changed: Collection[str], *,
                    from_shell: bool = False) -> None:
    if before is None:
        return
    candidates = {os.fsencode(name) for name in changed} - before
    if from_shell:
        candidates = {path for path in candidates if not _build_output(path)}
    if candidates:
        untracked = run_git("ls-files", "-z", "--others", "--exclude-standard", "--", ".",
                            cwd=workdir, capture_output=True, check=True)
        paths = candidates.intersection(untracked.stdout.split(b"\0"))
        if paths:
            run_git("--literal-pathspecs", "add", "--intent-to-add", "--pathspec-from-file=-", "--pathspec-file-nul",
                    cwd=workdir, input=b"\0".join(sorted(paths)) + b"\0", capture_output=True, check=True)
