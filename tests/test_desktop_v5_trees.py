"""The only Git repositories touched by these tests are local scratch repos."""

import os
from pathlib import Path
import subprocess

import pytest

from scripts import desktop_v5_trees as trees


def git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()


def commit(repo: Path, label: str, *parents: str) -> str:
    parent_args = [value for parent in parents for value in ("-p", parent)]
    return git(repo, "commit-tree", git(repo, "write-tree"), "-m", label, *parent_args)


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    for key in list(os.environ):
        if key.startswith("GIT_"):
            monkeypatch.delenv(key)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "")
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "test")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "test@example.invalid")
    repo = tmp_path / "EXP 008"
    repo.mkdir()
    git(repo, "init", "--quiet", "--initial-branch=eval", "--object-format=sha1")
    (repo / "file").write_text("common")
    git(repo, "add", "file")
    base = commit(repo, "base")
    git(repo, "update-ref", "refs/heads/eval", base)
    pins = {key: commit(repo, key, base) for key in trees.DIRECTIONS}
    for key, sha in pins.items():
        git(repo, "update-ref", f"refs/remotes/origin/competition/{key}", sha)
    monkeypatch.setattr(trees, "_PINS", pins)
    (repo / "file").write_text("work in progress")
    return repo, tmp_path / "Loop v5" / "trees", pins


def test_all_lanes_resume_without_touching_eval_and_audit_stays_frozen(workspace, monkeypatch):
    repo, root, pins = workspace
    original = git(repo, "rev-parse", "HEAD")
    monkeypatch.setenv("GIT_DIR", str(repo / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(repo))
    assert trees.prepare(repo, root) == pins and len(pins) == 8
    monkeypatch.delenv("GIT_DIR")
    monkeypatch.delenv("GIT_WORK_TREE")
    assert {d: trees.revision(root, d) for d in pins} == pins
    lane = "08-measurement"
    old = pins[lane]
    assert trees.prepare_auditor(repo, root, old) == old
    before = git(repo, "worktree", "list", "--porcelain").count("worktree ")
    new = commit(root / lane, "new audit", old)
    git(root / lane, "update-ref", "HEAD", new, old)
    assert trees.prepare(repo, root) == {**pins, lane: new}
    trees.require_descendant(root, lane, old, new)
    trees.require_descendant(root, lane, new, new)
    assert trees.prepare_auditor(repo, root, old) == old
    with pytest.raises(ValueError, match="auditor_drift"):
        trees.prepare_auditor(repo, root, new)
    assert trees.revision(root / ".audit", lane) == old
    assert git(repo, "worktree", "list", "--porcelain").count("worktree ") == before == 10
    assert git(repo, "branch", "--show-current") == "eval"
    assert git(repo, "rev-parse", "HEAD") == original
    assert (repo / "file").read_text() == "work in progress"


def test_mismatched_remote_or_preexisting_directory_blocks_creation(workspace):
    repo, root, pins = workspace
    name = trees.DIRECTIONS[-1]
    ref = f"refs/remotes/origin/competition/{name}"
    git(repo, "update-ref", "-d", ref)
    with pytest.raises(ValueError, match="missing_competition_ref"):
        trees.prepare(repo, root)
    git(repo, "update-ref", ref, pins[trees.DIRECTIONS[0]])
    with pytest.raises(ValueError, match="invalid_lineage"):
        trees.prepare(repo, root)
    assert not root.exists()
    git(repo, "update-ref", ref, pins[name])
    (root / name).mkdir(parents=True)
    with pytest.raises(ValueError, match="invalid_worktree"):
        trees.prepare(repo, root)
    assert list(root.iterdir()) == [root / name] and not list((root / name).iterdir())


def test_dirty_or_attached_lane_cannot_be_silently_reused(workspace):
    repo, root, pins = workspace
    trees.prepare(repo, root)
    lane, other = trees.DIRECTIONS[:2]
    tree = root / lane
    (tree / "untracked").write_text("unsaved")
    with pytest.raises(ValueError, match="dirty_worktree"):
        trees.prepare(repo, root)
    assert trees.revision(root, other) == pins[other]
    assert (tree / "untracked").read_text() == "unsaved"
    git(tree, "switch", "--quiet", "-c", "unexpected")
    with pytest.raises(ValueError, match="foreign_worktree"):
        trees.revision(root, lane)
    assert git(tree, "branch", "--show-current") == "unexpected"
    with pytest.raises(ValueError, match="unknown_direction"):
        trees.revision(root, "../eval")


def test_linear_history_only_without_cross_lane_merges_or_rewrites(workspace):
    repo, root, pins = workspace
    trees.prepare(repo, root)
    lane, other = trees.DIRECTIONS[:2]
    initial = pins[lane]
    first = commit(repo, "first", initial)
    second = commit(repo, "second", first)
    trees.require_descendant(root, lane, initial, second)
    merge = commit(repo, "merge", second, pins[other])
    fork = commit(repo, "fork", initial)
    for old, new in [(first, initial), (first, fork), (initial, merge),
                     (pins[other], pins[other]), (initial, pins[other])]:
        with pytest.raises(ValueError, match="invalid_lineage"):
            trees.require_descendant(root, lane, old, new)
    with pytest.raises(ValueError, match="invalid_commit"):
        trees.require_descendant(root, lane, initial, "HEAD")
    git(root / lane, "update-ref", "HEAD", merge, initial)
    with pytest.raises(ValueError, match="invalid_lineage"):
        trees.revision(root, lane)
