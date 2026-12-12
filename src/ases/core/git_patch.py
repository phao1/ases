"""Expose files created by edit tools to the platform's plain git diff."""

import os
import subprocess
import sys
from collections.abc import Callable, Collection
from pathlib import Path

from ases import platform

# Build outputs a shell command may leave behind when the task repository does not ignore them.
# Files the agent creates explicitly (Write) are always kept; only shell-created files are filtered.
_BUILD_DIRS = frozenset({b"target", b"build", b"dist", b"out", b"bin", b".gradle", b".m2", b".idea", b"node_modules"})
_BINARY_SUFFIXES = (b".class", b".jar", b".war", b".pyc", b".pyo", b".o", b".so", b".dll", b".exe", b".a")


def _build_output(path: bytes) -> bool:
    parts = path.split(b"/")
    return any(part in _BUILD_DIRS for part in parts[:-1]) or path.lower().endswith(_BINARY_SUFFIXES)


def _git(workdir: Path, *args: str, data: bytes | None = None) -> bytes:
    # No inherited GIT_DIR/GIT_INDEX_FILE or model credentials in the subprocess.
    allowed = ("HOME", "XDG_CONFIG_HOME", "LD_LIBRARY_PATH", "LD_LIBRARY_PATH_ORIG")
    env = {name: os.environ[name] for name in allowed if name in os.environ}
    env.update(PATH=platform.host_path(), GIT_TERMINAL_PROMPT="0")
    if getattr(sys, "frozen", False) or "LD_LIBRARY_PATH_ORIG" in env:
        platform.restore_library_path(env)
    return platform.run_git("--literal-pathspecs", "-c", f"core.hooksPath={os.devnull}", *args, cwd=workdir,
                            env=env, input=data, capture_output=True, check=True, timeout=15).stdout


def initial_paths(workdir: Path) -> set[bytes] | None:
    # Include ignored files in the snapshot in case a tool later changes the ignore rules.
    try:
        return set(_git(workdir, "ls-files", "-z", "--cached", "--others", "--", ".").split(b"\0"))
    except (OSError, subprocess.SubprocessError):
        return None


def include_untracked(workdir: Path, accept: Callable[[bytes], bool], *, from_shell: bool) -> int:
    """Mark selected unignored paths as intent-to-add, leaving file contents unstaged."""
    names = _git(workdir, "ls-files", "-z", "--others", "--exclude-standard", "--", ".")
    paths = {path for path in names.split(b"\0") if path and not (from_shell and _build_output(path)) and accept(path)}
    if paths:
        _git(workdir, "add", "--intent-to-add", "--pathspec-from-file=-", "--pathspec-file-nul",
             data=b"\0".join(sorted(paths)) + b"\0")
    return len(paths)


def include_created(workdir: Path, before: set[bytes] | None, changed: Collection[str], *,
                    from_shell: bool = False) -> None:
    if before is None:
        return
    candidates = {os.fsencode(name) for name in changed} - before
    if candidates:
        include_untracked(workdir, candidates.__contains__, from_shell=from_shell)
