from pathlib import Path

import pytest

from ases import eval_patch, platform
from ases.core import git_patch
from ases.repository import MAX_SOURCE_BYTES


def _git(root: Path, *args: str) -> bytes:
    return platform.run_git(*args, cwd=root, capture_output=True, check=True).stdout


@pytest.fixture
def repo(tmp_path):
    _git(tmp_path, "init", "-q")
    (tmp_path / "base.py").write_text("value = 1\n")
    _git(tmp_path, "add", "base.py")
    _git(tmp_path, "-c", "user.name=ASES", "-c", "user.email=test@example.invalid", "commit", "-qm", "base")
    return tmp_path


def test_new_file_only_yields_patch_without_staging_content(repo):
    before = git_patch.initial_paths(repo)
    (repo / "helper.py").write_text("value = 2\n")
    assert not _git(repo, "diff")
    assert eval_patch.expose_new_files(repo, before) == 1
    patch = _git(repo, "diff")
    assert b"+++ b/helper.py" in patch and b"+value = 2" in patch
    assert not _git(repo, "diff", "--cached")
    assert eval_patch.expose_new_files(repo, before) == 0


def test_only_new_literal_paths_in_task_directory_are_exposed(repo):
    root = repo / "app"
    root.mkdir()
    (root / "case1.py").write_text("previous = True")
    (root / ".gitignore").write_text("old.py\n")
    (root / "old.py").write_text("previous = True")
    (repo / "base.py").write_text("value = 3\n")
    _git(repo, "add", "base.py")
    staged = _git(repo, "diff", "--cached")
    before = git_patch.initial_paths(root)
    (repo / "outside.py").write_text("out = True")
    (root / ".gitignore").write_text("ignored.py\n")
    (root / "ignored.py").write_text("ignore = True")
    (root / "case[1].py").write_text("new = True")
    (root / "-测试 file.py").write_text("new = True")
    assert eval_patch.expose_new_files(root, before) == 2
    assert set(_git(repo, "diff", "--name-only", "-z").decode().split("\0")) == {
        "app/case[1].py", "app/-测试 file.py", ""}
    assert _git(repo, "diff", "--cached") == staged


def test_skip_private_generated_and_binary_outputs(repo):
    before = git_patch.initial_paths(repo)
    for name in ("build/lib/new.py", "bin/generated.py", "target/report.xml", ".cache/dump.json", "node_modules/x/test.js",
                 ".ases/trace.json", "eval-platform.json", "foo.egg-info/SOURCES.txt", "test.log"):
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("generated\n")
    (repo / "artifact.cpp").write_bytes(b"header\0binary")
    (repo / "binary.py").write_bytes(b"\xff\xff")
    (repo / "huge.txt").write_bytes(b"x" * (MAX_SOURCE_BYTES + 1))
    if not platform.WINDOWS:
        (repo / "linked.py").symlink_to("base.py")
    assert eval_patch.expose_new_files(repo, before) == 0
    assert not _git(repo, "diff")
    assert not _git(repo, "diff", "--cached")


def test_missing_git_at_start_does_not_expose_preexisting_files(repo, monkeypatch):
    (repo / "existing.py").write_text("previous = True")

    def no_git(*args, **kwargs):
        raise FileNotFoundError()

    with monkeypatch.context() as patch:
        patch.setattr(platform, "run_git", no_git)
        before = git_patch.initial_paths(repo)
    assert before is None
    assert eval_patch.expose_new_files(repo, before) == 0
    assert not _git(repo, "diff")
