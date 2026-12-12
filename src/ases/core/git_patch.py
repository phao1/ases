"""Expose files created by edit tools to the platform's plain git diff."""

import os
from collections.abc import Collection
from pathlib import Path

from ases.platform import run_git


def initial_paths(workdir: Path) -> set[bytes] | None:
    # Include ignored files in the snapshot in case a tool later changes the ignore rules.
    try:
        result = run_git("ls-files", "-z", "--cached", "--others", "--", ".", cwd=workdir, capture_output=True)
    except FileNotFoundError:
        return None
    return set(result.stdout.split(b"\0")) if result.returncode == 0 else None


def include_created(workdir: Path, before: set[bytes] | None, changed: Collection[str]) -> None:
    if before is None:
        return
    candidates = {os.fsencode(name) for name in changed} - before
    if candidates:
        untracked = run_git("ls-files", "-z", "--others", "--exclude-standard", "--", ".",
                            cwd=workdir, capture_output=True, check=True)
        paths = candidates.intersection(untracked.stdout.split(b"\0"))
        if paths:
            run_git("--literal-pathspecs", "add", "--intent-to-add", "--pathspec-from-file=-", "--pathspec-file-nul",
                    cwd=workdir, input=b"\0".join(sorted(paths)) + b"\0", capture_output=True, check=True)
