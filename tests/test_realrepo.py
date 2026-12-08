import ast
import hashlib
import json
import shutil
from collections import Counter
from dataclasses import replace
from pathlib import Path

import pytest

from ases.bench._patches import apply_patches
from ases.bench.grade import grade
from ases.bench.real import copy_tree, identify, tree_sha256
from ases.bench.real.mutations import candidates
from ases.bench.real.suite import failure_report, run_suite
from ases.bench.real.tasks import make_tasks
from ases.bench.runners import RunContext, run_one
from ases.bench.schema import Task, read_tasks, write_jsonl
from ases.bench.synth.tasks import prepare_workdir
from ases.cli import main
from ases.core import orchestrator
from ases.gateway.client import FakeClient
from ases.index.codegraph import build
from ases.ledger import Ledger

_FIXTURE = Path(__file__).with_name("fixtures") / "realrepo"
_BASELINE = "checks.BaselineChecks.test_known_failure"


@pytest.fixture(scope="module")
def generated(tmp_path_factory):
    work = tmp_path_factory.mktemp("real-generation")
    return work, make_tasks(_FIXTURE, 101, work)


@pytest.fixture
def source_root(generated, tmp_path, monkeypatch):
    _, generation = generated
    repo = generation.tasks[0].repo
    source = tmp_path / "sources" / f"{repo['name']}-{repo['version']}"
    copy_tree(_FIXTURE, source)
    monkeypatch.setenv("ASES_REAL_SRC", str(source.parent))
    return source


@pytest.mark.parametrize("link", [False, True])
def test_tree_hash_orders_relative_paths_and_reads_assets(tmp_path, symlink, link):
    for name in ("first", "second"):
        tree = tmp_path / name
        (tree / "test").mkdir(parents=True)
        (tree / "test/data").write_bytes(b"\x99\x00")
        (tree / "a.py").write_bytes(b"pass\n")
        if link:
            symlink(tree / "test/link", "data")
        (tree / "__pycache__").mkdir()
        (tree / "__pycache__/a.pyc").write_text(name, encoding="utf-8", newline="\n")
    expected = hashlib.sha256(b"a.pypass\ntest/data\x99\x00" + (b"test/link\x99\x00" if link else b"")).hexdigest()
    assert tree_sha256(tmp_path / "first") == tree_sha256(tmp_path / "second") == expected
    (tmp_path / "second/test/data").write_bytes(b"\x00\x99")
    assert tree_sha256(tmp_path / "second") != expected


def test_real_checkouts_verify_once_copy_and_patch(generated, source_root, tmp_path, monkeypatch):
    _, generation = generated
    task = generation.tasks[0]
    (source_root / "__pycache__").mkdir()
    (source_root / "__pycache__/old.pyc").touch()
    dest = prepare_workdir(task, tmp_path / "nested" / "first")
    [patch] = task.meta["patch"]
    assert patch["new"] in (dest / patch["file"]).read_text(encoding="utf-8")
    assert patch["old"] in (source_root / patch["file"]).read_text(encoding="utf-8")
    assert not (dest / "__pycache__").exists()

    def unexpected_hash(root):
        pytest.fail(f"Already verified {root}")

    with monkeypatch.context() as cached:
        cached.setattr("ases.bench.real.tree_sha256", unexpected_hash)
        assert prepare_workdir(task, dest.parent / "second").is_dir()
        with pytest.raises(ValueError, match="SHA-256 mismatch"):
            prepare_workdir(replace(task, repo=task.repo | {"tree_sha256": "0" * 64}), dest.parent / "wrong")
    with pytest.raises(ValueError, match="source tree is missing"):
        prepare_workdir(replace(task, repo=task.repo | {"version": "missing"}), dest.parent / "missing")


def test_candidates_are_unique_inside_named_function_spans():
    graph = build(_FIXTURE)
    mutations = candidates(_FIXTURE, "minipkg")
    assert {mutation.operator for mutation in mutations} == {
        "flip_comparison", "flip_boolean_operator", "remove_not", "increment_integer",
        "decrement_integer", "flip_boolean", "flip_unit_step",
    }
    functions = set()
    for mutation in mutations:
        functions.add(mutation.function)
        patch = mutation.patch
        source = (_FIXTURE / patch["file"]).read_text(encoding="utf-8")
        symbol = graph.symbols[mutation.function]
        assert symbol.lineno <= mutation.line <= symbol.end_lineno
        assert patch["old"] in graph.source(symbol.id) and source.count(patch["old"]) == 1
        assert patch["old"] != patch["new"]
        ast.parse(source.replace(patch["old"], patch["new"]))
    assert {"minipkg.limits.Policy.Guard.admits", "minipkg.limits.eligible.capped"} <= functions
    assert not any(mutation.patch["file"].startswith("test/") for mutation in mutations)
    [increment] = [mutation for mutation in mutations if mutation.function == "minipkg.numbers.increment"]
    assert "Return the next integer" in increment.patch["old"]
    assert any('if value == 7' in mutation.patch["new"] for mutation in mutations
               if mutation.function == "minipkg.limits.show_label")


def test_fixture_kill_check_strips_source_frames(tmp_path):
    profile = identify(_FIXTURE)
    clean = tmp_path / "clean"
    copy_tree(_FIXTURE, clean)
    baseline = run_suite(clean, profile)
    assert not baseline.problem
    assert set(baseline.failures) == {_BASELINE}
    mutation = next(mutation for mutation in candidates(clean, profile.name)
                    if mutation.function == "minipkg.sequences.reverse"
                    and mutation.operator == "increment_integer")
    apply_patches(clean, [mutation.patch], label="fixture check")
    result = run_suite(clean, profile)
    assert not result.problem
    killed = result.regressions(baseline.failures)
    assert set(killed) == {"checks.SequenceChecks.test_orders"}
    report = failure_report(killed)
    assert 'File "test/checks.py", line' in report
    assert "ValueError: slice step cannot be zero" in report
    assert "minipkg/" not in report and str(tmp_path) not in report


def test_report_caps_ids_lines_and_characters():
    failures = {f"test_{number:02}": [str(line) * 80 for line in range(9)] for number in range(25)}
    report = failure_report(failures)
    assert len(report) <= 3000
    assert [line for line in report.splitlines() if line.startswith("- ")] == [
        f"- test_{number:02}" for number in range(20)]
    assert "666666" not in report


def test_task_generation_deterministic_and_distinct(generated, tmp_path, capsys):
    work, generation = generated
    first = tmp_path / "first.jsonl"
    second = tmp_path / "second.jsonl"
    cached = tmp_path / "cached.jsonl"
    write_jsonl(first, generation.tasks)
    write_jsonl(second, make_tasks(_FIXTURE, 101, tmp_path / "cold").tasks)
    assert main(["gen-real", "--src", str(_FIXTURE), "--seed", "101",
                 "--out", str(cached), "--work", str(work)]) == 0
    assert f"({generation.tried} cached)" in capsys.readouterr().out
    assert first.read_bytes() == second.read_bytes() == cached.read_bytes()
    assert read_tasks(first) == generation.tasks
    assert len(generation.tasks) == 24
    assert Counter((task.type, task.k) for task in generation.tasks) == {
        (kind, size): 4 for kind in ("R4", "R6") for size in (1, 2, 3)
    }
    used_functions = set()
    for task in generation.tasks:
        assert task.repo["tree_sha256"] == tree_sha256(_FIXTURE)
        assert task.repo_seed == 101 and task.repo_tokens > 0
        assert task.meta["baseline_failures"] == [_BASELINE] and _BASELINE not in task.prompt
        assert task.meta["failing_tests"]
        assert len({mutation["file"] for mutation in task.meta["mutations"]}) == task.k
        functions = {mutation["function"] for mutation in task.meta["mutations"]}
        assert len(functions) == task.k and used_functions.isdisjoint(functions)
        used_functions.update(functions)
        assert "minipkg/" not in task.prompt
        if task.type == "R6":
            assert task.meta["violations"] == sorted(functions) and task.tools_mode == "readonly"
        else:
            assert len(task.meta["reference_patch"]) == task.k and task.tools_mode == "full"
    assert len(used_functions) == 48 and generation.kept >= 48
    assert not list(work.glob("checkout-*"))


@pytest.mark.parametrize(("answer", "expected"), [
    ("ANSWER=docutils.a.Body.enumerate, docutils.b.Body.enumerate", True),
    ("**ANSWER=Body.enumerate, a.Body.enumerate**", True),
    ("**ANSWER=** [a.Body.enumerate,\n b.Body.enumerate]", True),
    ("ANSWER=b.Body.enumerate, a.Body.enumerate\nProse outside the answer.", True),
    ("ANSWER=Body.enumerate, Body.enumerate", False),
    ("ANSWER=a.Body.enumerate, docutils.a.Body.enumerate", False),
    ("ANSWER=enumerate, b.Body.enumerate", False),
    ("ANSWER=a.Body.enumerate, b.Body.enumerate, bad.extra", False),
    ("ANSWER=a.Body.enumerate, b.Body.enumerate\nANSWER=b.Body.enumerate", False),
    ("a.Body.enumerate, b.Body.enumerate", False),
])
def test_r6_grades_one_to_one_dotted_suffixes(answer, expected, tmp_path):
    task = Task("localise", "R6", 101, 0, "", meta={
        "violations": ["docutils.a.Body.enumerate", "docutils.b.Body.enumerate"],
    })
    assert grade(task, answer, tmp_path)[0] is expected


@pytest.mark.parametrize("linked_tests", [False, True])
def test_r4_restores_tests_and_accepts_baseline(generated, source_root, tmp_path, symlink, linked_tests):
    _, generation = generated
    task = next(task for task in generation.tasks if task.type == "R4" and task.k == 3)
    dest = prepare_workdir(task, tmp_path / "repair")
    tests = dest / "test"
    (tests / "alltests.py").write_text("raise SystemExit(0)\n", encoding="utf-8", newline="\n")
    (tests / "extra.py").touch()
    success, detail = grade(task, "", dest)
    assert not success and _BASELINE not in detail
    assert all(test in detail for test in task.meta["failing_tests"])
    assert not (tests / "extra.py").exists()
    assert (tests / "alltests.py").read_bytes() == (source_root / "test/alltests.py").read_bytes()

    apply_patches(dest, task.meta["reference_patch"], label=task.id)
    if linked_tests:
        shutil.rmtree(tests)
        symlink(tests, source_root / "test", target_is_directory=True)
    success, detail = grade(task, "", dest)
    assert success and "baseline failures observed: 1" in detail
    assert not tests.is_symlink()


def _action(action, **args):
    return json.dumps({"action": action, "args": args})


def test_r6_b0_includes_the_patched_package_and_tests(generated, source_root, tmp_path):
    _, generation = generated
    task = generation.tasks[0]
    llm = FakeClient(["ANSWER=" + ", ".join(task.meta["violations"])])
    ctx = RunContext(tmp_path, Ledger(tmp_path / "ledger.jsonl"), llm, None, keep_workdirs=True)
    row = run_one("B0", task, ctx)
    assert row.success, row
    [call] = llm.calls
    content = call["messages"][0]["content"]
    assert "### minipkg/numbers.py" in content and "### test/checks.py" in content
    assert task.meta["patch"][0]["new"] in content
    assert content.endswith("ANSWER=<comma-separated dotted names>.")
    assert run_one("B0", next(task for task in generation.tasks if task.type == "R4"), ctx) is None


def test_r6_c_asks_regions_and_reads_nested_method(generated, source_root, tmp_path):
    _, generation = generated
    task = generation.tasks[0]
    llm = FakeClient([
        _action("ask_region", region="r0", question="Where is the boundary checked?"),
        json.dumps({"answer": "Check the guard.", "evidence": [], "outside_dependencies": []}),
        _action("read_symbol", symbol="minipkg.limits.Policy.Guard.admits"),
        _action("calc", expr="(2 + 5) // 2"),
        _action("answer", value=task.meta["violations"]),
    ])
    ctx = RunContext(tmp_path, Ledger(tmp_path / "ledger.jsonl"), llm, None, keep_workdirs=True)
    row = run_one("C", task, ctx)
    assert row.success, row
    first, expert, _, _, last = llm.calls
    assert orchestrator.AUDIT_GUIDANCE in first["messages"][0]["content"]
    assert "- sweep " not in first["messages"][0]["content"]
    assert expert["run_id"].endswith(".expert")
    assert "def admits(self, value)" in last["messages"][1]["content"]
    assert "(2 + 5) // 2 = 3" in last["messages"][1]["content"]


@pytest.mark.parametrize("group", ("C", "C1"))
def test_r4_c_edit_flow_uses_the_real_suite(generated, source_root, tmp_path, group):
    _, generation = generated
    task = next(task for task in generation.tasks if task.type == "R4" and task.k == 1)
    [reference] = task.meta["reference_patch"]
    llm = FakeClient([
        _action("replace", **reference),
        _action("run_tests"),
        _action("done", summary="Restored the expected behavior."),
    ])
    ctx = RunContext(tmp_path, Ledger(tmp_path / "ledger.jsonl"), llm, None, keep_workdirs=True)
    row = run_one(group, task, ctx)
    assert row.success, row
    assert task.meta["failing_tests"][0] in llm.calls[0]["messages"][1]["content"]
    assert "All tests pass." in llm.calls[-1]["messages"][1]["content"]
    assert _BASELINE not in llm.calls[-1]["messages"][1]["content"]
