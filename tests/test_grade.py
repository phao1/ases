import subprocess
from pathlib import Path

import pytest

from ases.bench import grade as grading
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


@pytest.fixture
def audit() -> Task:
    return Task(id="audit", type="T6", repo_seed=0, repo_tokens=8000, prompt="",
                tools_mode="readonly", meta={"violations": ["risk.format_line", "tax.WeeklyLimit"]})


@pytest.mark.parametrize("response", (
    "ANSWER=risk.format_line, tax.WeeklyLimit",
    "ANSWER=other.earlier\nAfter checking again\n ANSWER = ('shop.tax.WeeklyLimit' \"risk.format_line\")",
    "`ANSWER=risk.format_line, shop.risk.format_line, tax.WeeklyLimit`",
    "ANSWER=[\n  'shop.risk.format_line',\n  \"tax.WeeklyLimit\"\n]\nSearched every module.",
    "ANSWER=shop.risk.format_line,\r\n  tax.WeeklyLimit",
    "ANSWER=\nshop.risk.format_line\ntax.WeeklyLimit",
    "ANSWER=risk.format_line, tax.WeeklyLimit\nThis text is outside the answer.",
    "ANSWER=shop.format_line,shop.WeeklyLimit",   # names are repo-unique: module part optional
    "**ANSWER=risk.format_line, tax.WeeklyLimit**",
))
def test_t6_accepts_set_and_formatting_variants(audit: Task, response: str, tmp_path: Path) -> None:
    assert grade(audit, response, tmp_path) == (
        True, "precision=1.000, recall=1.000, F1=1.000, missed=[], extra=[]",
    )


@pytest.mark.parametrize(("response", "detail"), (
    ("ANSWER=risk.format_line", "precision=1.000, recall=0.500, F1=0.667, missed=['WeeklyLimit'], extra=[]"),
    ("ANSWER=risk.format_line, tax.WeeklyLimit, shop.fees.excess",
     "precision=0.667, recall=1.000, F1=0.800, missed=[], extra=['excess']"),
    ("ANSWER=risk.format_line, tax.WeeklyLimit\nANSWER=fees.excess",
     "precision=0.000, recall=0.000, F1=0.000, missed=['WeeklyLimit', 'format_line'], extra=['excess']"),
    ("I found risk.format_line and tax.WeeklyLimit.",
     "precision=0.000, recall=0.000, F1=0.000, missed=['WeeklyLimit', 'format_line'], extra=[]"),
))
def test_t6_rejects_inexact_and_missing_answers(audit: Task, response: str, detail: str, tmp_path: Path) -> None:
    assert grade(audit, response, tmp_path) == (False, detail)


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
    path.write_text(path.read_text(encoding="utf-8").replace(patch["old"], patch["new"], 1), encoding="utf-8", newline="\n")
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

    monkeypatch.setattr(grading, "run_process", timeout)
    success, detail = grade(task, "", tmp_path)
    assert not success
    assert "partial pytest output" in detail and "180 seconds" in detail
    assert not (tmp_path / "tests" / "_hidden").exists()
