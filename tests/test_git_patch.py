import subprocess
from pathlib import Path

from ases.core import git_patch


def _git(root: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=root, check=True, capture_output=True, text=True).stdout


def _repo(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "-q")
    (tmp_path / "app.py").write_text("x = 1\n")
    (tmp_path / "old_untracked.txt").write_text("keep out\n")
    _git(tmp_path, "add", "app.py")
    _git(tmp_path, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "base")
    return tmp_path


def test_written_file_appears_in_plain_git_diff(tmp_path):
    root = _repo(tmp_path)
    before = git_patch.initial_paths(root)
    (root / "pkg").mkdir()
    (root / "pkg" / "new.py").write_text("y = 2\n")
    git_patch.include_created(root, before, ["pkg/new.py", "old_untracked.txt"])
    diff = _git(root, "diff")
    assert "new file mode" in diff and "+y = 2" in diff
    assert "old_untracked.txt" not in diff


def test_shell_build_outputs_stay_out_of_the_patch(tmp_path):
    root = _repo(tmp_path)
    before = git_patch.initial_paths(root)
    (root / "target" / "classes").mkdir(parents=True)
    (root / "target" / "classes" / "A.class").write_bytes(b"\xca\xfe\xba\xbe")
    (root / "lib.jar").write_bytes(b"PK")
    (root / "notes.md").write_text("made by a script\n")
    git_patch.include_created(root, before, ["target/classes/A.class", "lib.jar", "notes.md"], from_shell=True)
    diff = _git(root, "diff", "--name-only")
    assert diff.split() == ["notes.md"]


def test_explicit_write_keeps_files_even_under_build_like_dirs(tmp_path):
    root = _repo(tmp_path)
    before = git_patch.initial_paths(root)
    (root / "build").mkdir()
    (root / "build" / "config.py").write_text("z = 3\n")
    git_patch.include_created(root, before, ["build/config.py"])
    assert _git(root, "diff", "--name-only").split() == ["build/config.py"]
