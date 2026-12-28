"""Prepare isolated local worktrees. Never fetch, switch an existing tree or update a ref."""

import os
from pathlib import Path
import re
import subprocess


# Independent children of main 04f18ba. The caller explicitly fetches the
# competition/* remote-tracking refs before preparing a new local workspace.
_PINS = {
    "01-address": "a39c22c1e4a005b2f54597520963dab15b77dba5",
    "02-partition": "0166b44cb05e42ef07d4ae1b321ae5534d5d823c",
    "03-navigation": "b22d84c9ac8f6c179f08b0201c7a61d6c4601f18",
    "04-protocol": "2a2a7b53194b6b4fbb391d475a76790fe53751f4",
    "05-consistency": "5552a896213d0c196b4e13d372d67f95a3d3d932",
    "06-merge": "e2794f6b4e79916389069e3c24378972c256558c",
    "07-consult": "fe7f02fa8d4b5bf2da2953c68975d013fa94e95c",
    "08-measurement": "79f113932240f5a92512233fc4881cc9950c3f41",
}
DIRECTIONS = tuple(_PINS)


def _git(repo: Path, *args: str, error: str = "invalid_worktree") -> str:
    # Inherited git paths can otherwise redirect a child operation back to eval.
    env = dict(os.environ, GIT_ALLOW_PROTOCOL="", GIT_NO_LAZY_FETCH="1", GIT_OPTIONAL_LOCKS="0")
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_NAMESPACE"):
        env.pop(key, None)
    try:
        data = subprocess.check_output(["git", "--no-replace-objects", *args], cwd=repo, env=env,
                                       stderr=subprocess.DEVNULL)
    except (OSError, subprocess.CalledProcessError):
        raise ValueError(error) from None
    return data.decode("utf-8", "replace").rstrip("\r\n")


def _path(root: Path, direction: str) -> Path:
    if direction not in _PINS:
        raise ValueError("unknown_direction")
    target = Path(os.path.abspath(root)) / direction
    if target.is_symlink() or target.resolve() != target:
        raise ValueError("invalid_tree_path")
    return target


def _line(repo: Path, old: str, new: str) -> None:
    if any(not isinstance(sha, str) or not re.fullmatch("[0-9a-f]{40}", sha) for sha in (old, new)):
        raise ValueError("invalid_commit")
    if old == new:
        return
    # An ancestor test alone also accepts a merge from a sibling technology.
    rows = _git(repo, "rev-list", "--first-parent", "--parents", f"{old}..{new}", error="invalid_lineage")
    expected = new
    for row in rows.splitlines():
        fields = row.split()
        if len(fields) != 2 or fields[0] != expected:
            raise ValueError("invalid_lineage")
        expected = fields[1]
    if expected != old:
        raise ValueError("invalid_lineage")


def require_descendant(root: Path, direction: str, old: str, new: str) -> None:
    """A later round may only reuse or linearly extend its own previous revision."""
    tree = _path(root, direction)
    _line(tree, _PINS[direction], old)
    _line(tree, old, new)


def _identity(repo: Path) -> tuple[Path, str, str]:
    data = _git(repo, "rev-parse", "--show-toplevel", "--git-common-dir", "HEAD", "--abbrev-ref", "HEAD")
    rows = data.splitlines()
    if len(rows) != 4 or Path(rows[0]).resolve() != repo.resolve():
        raise ValueError("invalid_worktree")
    return (repo / rows[1]).resolve(), rows[2], rows[3]


def _inspect(tree: Path, common: Path | None = None) -> str:
    if not (tree / ".git").is_file():
        raise ValueError("invalid_worktree")
    owner, head, branch = _identity(tree)
    if branch != "HEAD" or (common is not None and owner != common):
        raise ValueError("foreign_worktree")
    if _git(tree, "status", "--porcelain", "--untracked-files=normal", "--ignore-submodules=none"):
        raise ValueError("dirty_worktree")
    _line(tree, _PINS[tree.name], head)
    return head


def revision(root: Path, direction: str) -> str:
    """Check one lane without requiring the other seven to be idle or clean."""
    return _inspect(_path(root, direction))


def _prepare(repo: Path, root: Path, starts: dict[str, str], *, fixed: bool) -> dict[str, str]:
    common, _, _ = _identity(repo)
    result = {}
    missing = []
    # Validate every existing lane and local ref before creating any new one.
    for direction, start in starts.items():
        tree = _path(root, direction)
        if tree.is_relative_to(common):
            raise ValueError("invalid_tree_path")
        _line(repo, _PINS[direction], start)
        result[direction] = start
        if tree.exists():
            head = _inspect(tree, common)
            if fixed and head != start:
                raise ValueError("auditor_drift")
            _line(repo, start, head)
            result[direction] = head
        else:
            missing.append(tree)
    for tree in missing:
        start = starts[tree.name]
        _git(repo, "worktree", "add", "--quiet", "--detach", str(tree), start, error="worktree_add_failed")
        if _inspect(tree, common) != start:
            raise ValueError("worktree_drift")
    return result


def prepare(repo: Path, root: Path) -> dict[str, str]:
    starts = {key: _git(repo, "rev-parse", "--verify", f"refs/remotes/origin/competition/{key}^{{commit}}",
                        error="missing_competition_ref") for key in DIRECTIONS}
    return _prepare(repo, root, starts, fixed=False)


def prepare_auditor(repo: Path, root: Path, commit: str) -> str:
    """Freeze a separate audit executable even while direction 08 is being developed."""
    name = DIRECTIONS[-1]
    return _prepare(repo, root / ".audit", {name: commit}, fixed=True)[name]
