"""Make new source files visible to the platform's unstaged Git diff."""

import os
import subprocess
from pathlib import Path

from ases import platform
from ases.java_source import is_java_config
from ases.paths import repo_relative
from ases.repository import MAX_SOURCE_BYTES, excluded, is_source

_OUTPUTS = {"build", "dist", "target", "out", "coverage", "htmlcov", "venv"}


def _git(workdir: Path, *args: str) -> bytes | None:
    # No inherited GIT_DIR/GIT_INDEX_FILE or model credentials in the subprocess.
    env = {name: os.environ[name] for name in ("HOME", "XDG_CONFIG_HOME") if name in os.environ}
    env.update(PATH=platform.host_path(), GIT_TERMINAL_PROMPT="0")
    try:
        result = platform.run_git("--literal-pathspecs", "-c", f"core.hooksPath={os.devnull}", *args,
                                  cwd=workdir, env=env, capture_output=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result.stdout if result.returncode == 0 else None


def untracked_files(workdir: Path) -> frozenset[str] | None:
    """Snapshot names before the attempt, including ignored files in case ignore rules change."""
    names = _git(workdir, "ls-files", "-z", "--others", "--cached", "--", ".")
    if names is None:
        return None
    return frozenset(os.fsdecode(name) for name in names.split(b"\0") if name)


def _source(workdir: Path, name: str) -> bool:
    relative = repo_relative(name)
    if relative is None or any(excluded(part) for part in relative.parts):
        return False
    if any(part.startswith(".") or part.endswith(".egg-info") or part in _OUTPUTS for part in relative.parts[:-1]):
        return False
    if not (is_source(relative) or is_java_config(relative)):
        return False
    path = workdir / relative
    try:
        if path.resolve() != path or not path.is_file():
            return False
        with platform.open_regular(path) as stream:
            content = stream.read(MAX_SOURCE_BYTES + 1)
        return len(content) <= MAX_SOURCE_BYTES and "\0" not in content.decode("utf-8")
    except (OSError, RuntimeError, ValueError):
        return False


def expose_new_files(workdir: Path, before: frozenset[str] | None) -> int:
    """Mark only newly created, unignored source files as intent-to-add, leaving content unstaged."""
    if before is None:
        return 0
    names = _git(workdir, "ls-files", "-z", "--others", "--exclude-standard", "--", ".")
    if not names:
        return 0
    root = workdir.resolve()
    added = [name for raw in names.split(b"\0") if raw and (name := os.fsdecode(raw)) not in before
             and _source(root, name)]
    if not added or _git(root, "add", "--intent-to-add", "--", *added) is None:
        return 0
    return len(added)
