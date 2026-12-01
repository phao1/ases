import subprocess
from pathlib import Path

import pytest

from ases.bench.grade import grade
from ases.bench.schema import Task
from ases.bench.synth.tasks import make_tasks, prepare_workdir


@pytest.mark.parametrize(
    ("answer", "response", "success"),
    (
        (42, "ANSWER=1\nAfter checking again:\nANSWER = 42", True),
        (42, "ANSWER=42\nANSWER=17", False),
        (-1234, "ANSWER = -1,234", True),
        (1234567, "ANSWER=+1_234,567", True),
        (0, "The answer is zero.", False),
        (3, "ANSWER=3.14", False),
    ),
)
def test_t2_grading(answer: int, response: str, success: bool, tmp_path: Path) -> None:
    task = Task(id="query", type="T2", repo_seed=0, repo_tokens=8000, prompt="", answer=answer)
    result, detail = grade(task, response, tmp_path)
    assert result is success
    assert detail


def test_edit_grading_with_and_without_reference_patch(tmp_path: Path) -> None:
    task = next(task for task in make_tasks(7, 8000, tmp_path) if task.type == "T1")
    repo = prepare_workdir(task, tmp_path / task.id)
    # The hidden copy of this test has the same assertion plus two extra cases.
    success, detail = grade(task, "", repo)
    assert not success
    assert "FAILED tests/_hidden/test_helper.py::" in detail
    assert "FAILED tests/test_visible.py::" in detail
    assert not (repo / "tests" / "_hidden").exists()

    [patch] = task.meta["reference_patch"]
    path = repo / patch["file"]
    path.write_text(path.read_text().replace(patch["old"], patch["new"], 1))
    success, detail = grade(task, "", repo)
    assert success, detail
    assert not (repo / "tests" / "_hidden").exists()


def test_hidden_tests_cleaned_up_after_timeout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    task = Task(
        id="slow", type="T3", repo_seed=0, repo_tokens=8000, prompt="",
        hidden_tests={"test_slow.py": "def test_slow():\n    assert True\n"},
    )

    def timeout(cmd: list[str], **kwargs: object) -> None:
        assert kwargs["timeout"] == 180
        assert cmd[1:] == ["-m", "pytest", "-q", "-p", "no:cacheprovider", "tests"]
        assert (tmp_path / "tests" / "_hidden" / "test_slow.py").exists()
        raise subprocess.TimeoutExpired(cmd, 180, output=b"partial pytest output")

    monkeypatch.setattr(subprocess, "run", timeout)
    success, detail = grade(task, "", tmp_path)
    assert not success
    assert "partial pytest output" in detail and "180 seconds" in detail
    assert not (tmp_path / "tests" / "_hidden").exists()
