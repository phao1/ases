import ast
import json
import subprocess
import sys
from collections import Counter
from collections.abc import Callable
from hashlib import sha256
from pathlib import Path
from random import Random

import pytest

from ases.agents.isolation import run_test_process
from ases.bench.grade import grade
from ases.bench.schema import Task, read_tasks, write_jsonl
from ases.bench.synth._filler import _AUDIT_MUTATIONS, _TEMPLATES, FillerBlock
from ases.bench.synth.tasks import make_tasks, prepare_workdir

_SEED = 1001
_TOKENS = 8000
_ORIGINAL_DEV_DIGESTS = {
    "s0": "fff2677234333305fce5c1aaa49ec08e8433a19979e9671880fa01b2d46652c8",
    "s0-180k": "5535af72ac51f784d6f0454fa3fb280d8ea62430caa8128bfecc5d5c8ade826c",
}
_EDIT_INSTRUCTION = "Edit the code in place. Keep all tests in `tests/` passing."


@pytest.fixture(scope="module")
def suite(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, list[Task]]:
    work = tmp_path_factory.mktemp("synth_suite")
    return work, make_tasks(_SEED, _TOKENS, work)


@pytest.fixture(scope="module", params=(("s0", 42_000), ("s0-180k", 180_000)), ids=("s0", "s0-180k"))
def dev_suite(
    request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory
) -> tuple[Path, Path, list[Task]]:
    folder, tokens = request.param
    work = tmp_path_factory.mktemp(folder)
    return work, Path("bench/data") / folder / "dev.jsonl", make_tasks(_SEED, tokens, work)


def _apply_reference(task: Task, repo: Path) -> None:
    for patch in task.meta["reference_patch"]:
        path = repo / patch["file"]
        source = path.read_text(encoding="utf-8")
        assert source.count(patch["old"]) == 1
        path.write_text(source.replace(patch["old"], patch["new"], 1), encoding="utf-8", newline="\n")


def _visible_tests(repo: Path) -> subprocess.CompletedProcess[str]:
    return run_test_process(
        [sys.executable, "-B", "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests"],
        cwd=repo, env={"PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"},
        text=True, capture_output=True, timeout=10, encoding="utf-8",
    )


def test_s0_task_mix_and_serialization(suite: tuple[Path, list[Task]], tmp_path: Path) -> None:
    _, tasks = suite
    assert Counter(task.type for task in tasks) == {"T1": 4, "T2": 12, "T3": 4, "T4": 4, "T6": 12}
    assert len({task.id for task in tasks}) == 36
    assert Counter(task.k for task in tasks if task.type == "T2") == {2: 3, 4: 3, 6: 3, 8: 3}
    assert [task.id for task in tasks[24:]] == [
        f"s0-t6-m{count}-{index:02}" for count in (1, 3, 5) for index in range(1, 5)
    ]
    for task in tasks:
        assert (task.repo_seed, task.repo_tokens) == (_SEED, _TOKENS)
        if task.type == "T6":
            assert task.tools_mode == "readonly"
            assert task.answer is None and not task.hidden_tests
            assert len(task.meta["violations"]) == len(task.meta["patch"]) == task.k
            assert "You cannot execute code." in task.prompt
            assert "ANSWER=<comma-separated list of module.name>" in task.prompt
            continue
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


def test_dev_sets_preserve_first_24_tasks(dev_suite: tuple[Path, Path, list[Task]], tmp_path: Path) -> None:
    _, relpath, tasks = dev_suite
    root = Path(__file__).resolve().parents[1]
    output = tmp_path / "dev.jsonl"
    write_jsonl(output, tasks)
    generated = output.read_bytes()
    lines = generated.splitlines(keepends=True)
    assert len(lines) == 36
    assert sha256(b"".join(lines[:24])).hexdigest() == _ORIGINAL_DEV_DIGESTS[relpath.parent.name]
    assert generated == (root / relpath).read_bytes()


@pytest.mark.parametrize("template", _TEMPLATES, ids=lambda template: template.__name__)
def test_filler_audit_mutations_change_behavior(template: Callable[[str, Random], str]) -> None:
    mutations = _AUDIT_MUTATIONS[template]
    assert len({(mutation.old, mutation.new) for mutation in mutations}) >= 3
    block = FillerBlock(template("daily_exposure", Random(0)), mutations)
    for mutation in mutations:
        symbol, old, new = block.audit_change("risk", mutation)
        assert block.source.count(old) == 1
        mutated = block.source.replace(old, new, 1)
        assert mutation.evaluate(block.source, symbol) != mutation.evaluate(mutated, symbol)
        assert ast.get_docstring(ast.parse(old).body[0]) == ast.get_docstring(ast.parse(new).body[0])


@pytest.mark.parametrize("index", range(12))
def test_audit_patches_are_spread_and_preserve_visible_tests(
    dev_suite: tuple[Path, Path, list[Task]], index: int
) -> None:
    work, _, tasks = dev_suite
    task = tasks[24 + index]
    repo = prepare_workdir(task, work / task.id)
    cached = work / "repos" / f"{task.repo_seed}-{task.repo_tokens}"
    manifest = json.loads((cached / ".synth_meta.json").read_text(encoding="utf-8"))
    excluded = {helper["target"] for helper in manifest["filler_tests"]}
    excluded.update(chain["entry"] for chain in manifest["chains"])
    excluded.update(step for chain in manifest["chains"] for step in chain["steps"])
    excluded.update(edit.meta["bug_symbol"] for edit in tasks if edit.type == "T1")

    targets = []
    modules = []
    for patch in task.meta["patch"]:
        file = patch["file"]
        original = (cached / file).read_text(encoding="utf-8")
        assert original.count(patch["old"]) == 1
        assert (repo / file).read_text(encoding="utf-8") == original.replace(patch["old"], patch["new"], 1)
        old_lines, new_lines = patch["old"].splitlines(), patch["new"].splitlines()
        assert sum(old != new for old, new in zip(old_lines, new_lines, strict=True)) == 1
        [definition] = ast.parse(patch["old"]).body
        assert isinstance(definition, (ast.FunctionDef, ast.ClassDef))
        module = Path(file).stem
        modules.append(module)
        targets.append(f"{module}.{definition.name}")
    assert len(set(modules)) == task.k
    assert sorted(targets) == task.meta["violations"]
    assert excluded.isdisjoint(targets)
    # Every domain module has filler at the two dev set sizes.
    domain_modules = [name for name in manifest["modules"] if name not in {"context", "config"}]
    indices = sorted(domain_modules.index(name) for name in modules)
    for band, position in enumerate(indices):
        assert band * len(domain_modules) // task.k <= position < (band + 1) * len(domain_modules) // task.k

    result = run_test_process(
        [sys.executable, "-B", "-c", """
import importlib
import pkgutil

import pytest
import shop

for module in pkgutil.iter_modules(shop.__path__):
    importlib.import_module(f"shop.{module.name}")
raise SystemExit(pytest.main(["-q", "-p", "no:cacheprovider", "tests/test_visible.py"]))
"""],
        cwd=repo, env={"PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"},
        text=True, capture_output=True, timeout=10, encoding="utf-8",
    )
    assert result.returncode == 0, result.stdout + result.stderr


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
    execution = run_test_process(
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
        cwd=repo, env={}, input=json.dumps(calls), text=True, capture_output=True, timeout=10, encoding="utf-8",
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
    old_source = cached.read_text(encoding="utf-8")
    assert (repo / patch["file"]).read_text(encoding="utf-8") == old_source.replace(patch["old"], patch["new"], 1)

    visible = _visible_tests(repo)
    assert visible.returncode == 1, visible.stdout + visible.stderr
    failures = [line for line in visible.stdout.splitlines() if line.startswith("FAILED ")]
    assert len(failures) == 1 and failures[0].startswith("FAILED tests/test_visible.py::"), visible.stdout
    _apply_reference(task, repo)
    success, detail = grade(task, "", repo)
    assert success, detail
    assert not (repo / "tests" / "_hidden").exists()
    assert (repo / patch["file"]).read_text(encoding="utf-8") == cached.read_text(encoding="utf-8") == old_source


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
