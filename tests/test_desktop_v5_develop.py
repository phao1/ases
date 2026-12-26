"""Offline developer handoff with scratch branches and remote-tracking refs."""

import os
from pathlib import Path
import re
import subprocess

import pytest

from scripts import desktop_v5_develop as dev, desktop_v5_trees as trees


def git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()


@pytest.fixture
def lane(tmp_path, monkeypatch):
    for key in list(os.environ):
        if key.startswith("GIT_"):
            monkeypatch.delenv(key)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "")
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "test")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "test@example.invalid")
    assert tuple(dev._MODULES) == trees.DIRECTIONS
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "--quiet", "--initial-branch=eval", "--object-format=sha1")
    for source in ("core/consult", "bench/loop_exposure", "core/blackboard"):
        path = repo / f"src/ases/{source}.py"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("initial = True\n")
    git(repo, "add", "src")
    git(repo, "commit", "--quiet", "-m", "common")
    root = tmp_path / "trees"
    for name in ("07-consult", "08-measurement"):
        parent = git(repo, "rev-parse", "HEAD")
        base = git(repo, "commit-tree", git(repo, "write-tree"), "-p", parent, "-m", name)
        monkeypatch.setitem(trees._PINS, name, base)
        git(repo, "update-ref", f"refs/remotes/origin/competition/{name}", base)
        git(repo, "worktree", "add", "--quiet", "--detach", str(root / name), base)
    return root


def proposal(root, name="07-consult"):
    base = trees.revision(root, name)
    pending = dev.request(root, name, base)
    assert re.fullmatch("[0-9a-f]{32}", pending["nonce"])
    assert all(k in pending["prompt"] for k in (f"competition/{name}", base, pending["nonce"], "BLOCKED"))
    return pending, dict(base=base, nonce=pending["nonce"], state="BLOCKED", commit=None)


def change(tree, path, content="changed = True\n", *, fetch=True):
    (tree / path).parent.mkdir(parents=True, exist_ok=True)
    (tree / path).write_text(content)
    git(tree, "add", path)
    git(tree, "commit", "--quiet", "-m", "candidate")
    new = git(tree, "rev-parse", "HEAD")
    if fetch:
        git(tree, "update-ref", f"refs/remotes/origin/competition/{tree.name}", new)
    return new


def test_both_lanes_develop_but_receipts_do_not_mix(lane):
    items = [proposal(lane, name) for name in ("07-consult", "08-measurement")]
    for pending, receipt in items:
        assert dev.receive(lane, pending, receipt) == pending["base"]
        tree = lane / pending["direction"]
        (tree / "tests").mkdir()
        (tree / "tests/test_new.py").write_text("def test_example(): pass")
        git(tree, "add", "tests")
        new = change(tree, dev._sources(tree.name)[0])
        receipt.update(state="READY_FOR_RETEST", commit=new)
        assert dev.receive(lane, pending, receipt) == new
    with pytest.raises(ValueError, match="invalid_receipt"):
        dev.receive(lane, items[0][0], items[1][1])


def test_reject_unknown_or_malformed_state_and_remote_or_local_drift(lane):
    pending, receipt = proposal(lane)
    tree = lane / pending["direction"]
    for edit in [dict(nonce="x"), dict(base="other"), dict(extra=True),
                 dict(state="ACCEPT"), dict(state="READY_FOR_RETEST"), dict(commit=pending["base"])]:
        with pytest.raises(ValueError, match="invalid_receipt"):
            dev.receive(lane, pending, dict(receipt, **edit))
    new = change(tree, "src/ases/core/consult.py", fetch=False)
    with pytest.raises(ValueError, match="head_drift"):
        dev.receive(lane, pending, receipt)
    with pytest.raises(ValueError, match="remote_drift"):
        dev.request(lane, tree.name, new)
    receipt.update(state="READY_FOR_RETEST", commit=new)
    with pytest.raises(ValueError, match="remote_drift"):
        dev.receive(lane, pending, receipt)
    receipt.update(commit=change(tree, "src/ases/core/consult.py", "version = 2"))
    with pytest.raises(ValueError, match="wrong_parent"):
        dev.receive(lane, pending, receipt)
    (tree / "unsaved").write_text("keep")
    with pytest.raises(ValueError, match="dirty_worktree"):
        dev.request(lane, tree.name, receipt["commit"])
    assert (tree / "unsaved").read_text() == "keep"


@pytest.mark.parametrize("path", [
    "scripts/competition_loop.py", "docs/competition/loop.json", "bench/data/dev.jsonl",
    "src/ases/bench/grade.py", "src/ases/bench/loop_exposure.py", "src/ases/core/blackboard.py",
    "src/ases/core/consult.py",
])
def test_reject_overreach_including_budget_inside_an_allowed_module(lane, path):
    pending, receipt = proposal(lane)
    new = change(lane / pending["direction"], path, "budget = 100\n")
    receipt.update(state="READY_FOR_RETEST", commit=new)
    with pytest.raises(ValueError, match="scope_violation|protected_change"):
        dev.receive(lane, pending, receipt)
