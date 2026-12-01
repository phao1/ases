import json
import subprocess
import sys
from collections import Counter
from pathlib import Path

import pytest

from ases.bench.grade import grade
from ases.bench.schema import Task, read_tasks, write_jsonl
from ases.bench.synth.tasks import make_tasks, prepare_workdir

_SEED = 1001
_TOKENS = 8000
_EDIT_INSTRUCTION = "Edit the code in place. Keep all tests in `tests/` passing."


@pytest.fixture(scope="module")
def suite(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, list[Task]]:
    work = tmp_path_factory.mktemp("synth_suite")
    return work, make_tasks(_SEED, _TOKENS, work)


def _apply_reference(task: Task, repo: Path) -> None:
    for patch in task.meta["reference_patch"]:
        path = repo / patch["file"]
        source = path.read_text()
        assert source.count(patch["old"]) == 1
        path.write_text(source.replace(patch["old"], patch["new"], 1))


def _visible_tests(repo: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests"],
        cwd=repo, env={"PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"},
        text=True, capture_output=True, timeout=10,
    )


def test_s0_task_mix_and_serialization(suite: tuple[Path, list[Task]], tmp_path: Path) -> None:
    _, tasks = suite
    assert Counter(task.type for task in tasks) == {"T1": 4, "T2": 12, "T3": 4, "T4": 4}
    assert len({task.id for task in tasks}) == 24
    assert Counter(task.k for task in tasks if task.type == "T2") == {2: 3, 4: 3, 6: 3, 8: 3}
    for task in tasks:
        assert (task.repo_seed, task.repo_tokens) == (_SEED, _TOKENS)
        if task.type == "T2":
            assert task.tools_mode == "readonly"
            assert isinstance(task.answer, int)
            assert not task.hidden_tests
        else:
            assert task.tools_mode == "full"
            assert task.hidden_tests
            assert task.prompt.endswith(_EDIT_INSTRUCTION)
        if task.type == "T1":
            assert task.k == 1
        else:
            assert task.meta["chain"]["k"] == task.k
        if task.type == "T3":
            assert task.k >= 3
        if task.type == "T4":
            assert task.k >= 4
            position = task.meta["chain"]["steps"].index(task.meta["bug_symbol"]) + 1
            assert position * 2 >= task.k

    output = tmp_path / "tasks.jsonl"
    write_jsonl(output, tasks)
    assert read_tasks(output) == tasks
    again = tmp_path / "again.jsonl"
    write_jsonl(again, make_tasks(_SEED, _TOKENS, tmp_path / "another_work_dir"))
    assert output.read_bytes() == again.read_bytes()


def test_t2_answers_match_independent_execution(suite: tuple[Path, list[Task]]) -> None:
    work, tasks = suite
    questions = [task for task in tasks if task.type == "T2"]
    repo = prepare_workdir(questions[0], work / "questions")
    assert not (repo / "tests" / "_hidden").exists()
    calls = []
    for task in questions:
        entry = task.meta["chain"]["entry"]
        inputs = task.meta["input"]
        ctx_fields = ", ".join(f"{name}={value!r}" for name, value in inputs["ctx"].items())
        assert f"`shop.{entry}(amount={inputs['amount']}, ctx=Context({ctx_fields}))`" in task.prompt
        calls.append([entry, inputs])
    execution = subprocess.run(
        [sys.executable, "-B", "-c", """
import json
import sys
from importlib import import_module

from shop.config import EU_REGIONS
from shop.context import Context

for entry, inputs in json.load(sys.stdin):
    module, name = entry.rsplit(".", 1)
    ctx = Context(**inputs["ctx"])
    assert ctx.tier == "gold" or ctx.region in EU_REGIONS
    print(getattr(import_module(f"shop.{module}"), name)(amount=inputs["amount"], ctx=ctx))
"""],
        cwd=repo, env={}, input=json.dumps(calls), text=True, capture_output=True, timeout=10,
    )
    assert execution.returncode == 0, execution.stderr
    assert [int(answer) for answer in execution.stdout.splitlines()] == [task.answer for task in questions]


@pytest.mark.parametrize("index", range(8))
def test_bug_fails_visible_and_reference_passes_all(suite: tuple[Path, list[Task]], index: int) -> None:
    work, tasks = suite
    task = [task for task in tasks if task.type in ("T1", "T4")][index]
    repo = prepare_workdir(task, work / task.id)
    assert not (repo / "tests" / "_hidden").exists()
    [patch] = task.meta["patch"]
    old_lines, new_lines = patch["old"].splitlines(), patch["new"].splitlines()
    assert sum(old != new for old, new in zip(old_lines, new_lines, strict=True)) == 1
    cached = work / "repos" / f"{_SEED}-{_TOKENS}" / patch["file"]
    old_source = cached.read_text()
    assert (repo / patch["file"]).read_text() == old_source.replace(patch["old"], patch["new"], 1)

    visible = _visible_tests(repo)
    assert visible.returncode == 1, visible.stdout + visible.stderr
    failures = [line for line in visible.stdout.splitlines() if line.startswith("FAILED ")]
    assert len(failures) == 1 and failures[0].startswith("FAILED tests/test_visible.py::"), visible.stdout
    _apply_reference(task, repo)
    success, detail = grade(task, "", repo)
    assert success, detail
    assert not (repo / "tests" / "_hidden").exists()
    assert (repo / patch["file"]).read_text() == cached.read_text() == old_source


@pytest.mark.parametrize("index", range(4))
def test_feature_requires_reference_to_pass_hidden(suite: tuple[Path, list[Task]], index: int) -> None:
    work, tasks = suite
    task = [task for task in tasks if task.type == "T3"][index]
    repo = prepare_workdir(task, work / task.id)
    assert not (repo / "tests" / "_hidden").exists()
    success, detail = grade(task, "", repo)
    assert not success, detail
    assert "FAILED tests/_hidden/test_promo.py::test_promo" in detail
    assert "FAILED tests/test_visible.py::" not in detail
    assert not (repo / "tests" / "_hidden").exists()
    _apply_reference(task, repo)
    success, detail = grade(task, "", repo)
    assert success, detail
