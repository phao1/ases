"""Collect new source files after standalone OpenCode runs outside ASES edit tools."""

import os
import subprocess
from pathlib import Path

from ases import platform
from ases.core import git_patch
from ases.java_source import is_java_config
from ases.paths import repo_relative
from ases.repository import MAX_SOURCE_BYTES, excluded, is_source

_OUTPUTS = {"coverage", "htmlcov", "venv"}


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


def expose_new_files(workdir: Path, before: set[bytes] | None) -> int:
    """Only native OpenCode needs a post-run scan. ASES registers each Write/Bash change directly."""
    if before is None:
        return 0
    try:
        root = workdir.resolve()
        return git_patch.include_untracked(
            root, lambda name: name not in before and _source(root, os.fsdecode(name)), from_shell=True)
    except (OSError, subprocess.SubprocessError):
        return 0
