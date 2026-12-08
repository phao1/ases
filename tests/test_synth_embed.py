import ast
import json
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from ases import cli, tokens
from ases.agents.isolation import run_test_process
from ases.bench.schema import read_tasks, write_jsonl
from ases.bench.synth.embed import embed_tasks, embedded_repo
from ases.bench.synth.tasks import make_tasks, prepare_workdir


def _tree(root: Path) -> dict[str, bytes]:
    return {path.relative_to(root).as_posix(): path.read_bytes()
            for path in root.rglob("*") if path.is_file()}


def _names(source: bytes) -> list[str]:
    return [node.name for node in ast.parse(source).body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))]


def test_gen_embed_reproducible_and_keeps_base_tasks(tmp_path: Path) -> None:
    seed, base, target = 1001, 42_000, 200_000
    base_tasks = make_tasks(seed, base, tmp_path / "first")
    task_file = tmp_path / "base.jsonl"
    write_jsonl(task_file, base_tasks)
    base_repo = tmp_path / "first" / "repos" / f"{seed}-{base}"
    base_tree = _tree(base_repo)
    runs = []
    for label in ("first", "second"):
        work = tmp_path / label
        out = work / "embedded.jsonl"
        assert cli.main(["gen-embed", "--tasks", str(task_file), "--tokens", str(target),
                         "--seed", "321", "--out", str(out), "--work", str(work)]) == 0
        tasks = read_tasks(out)
        recipe = tasks[0].embedding
        assert recipe is not None
        assert all(task.embedding == recipe and task.repo_tokens == target for task in tasks)
        assert [replace(task, repo_tokens=base, embedding=None) for task in tasks] == base_tasks
        repo = embedded_repo(work, seed, target, recipe)
        runs.append((out.read_bytes(), _tree(repo)))

    (out_bytes, tree), second_run = runs
    assert (out_bytes, tree) == second_run
    assert _tree(base_repo) == base_tree
    assert all(tree[path] == source for path, source in base_tree.items() if path != ".synth_meta.json")
    filler = {path: source for path, source in tree.items() if path.startswith("shop/ext_")}
    assert any(path.startswith("shop/ext_02/") for path in filler)
    estimate = sum(tokens.estimate(source.decode()) for path, source in tree.items() if path.endswith(".py"))
    assert 0.95 * target <= estimate <= 1.05 * target
    assert json.loads(tree[".synth_meta.json"])["actual_tokens"] == estimate
    base_names = {name for path, source in base_tree.items() if path.endswith(".py")
                  for name in _names(source)}
    filler_names = [name for source in filler.values() for name in _names(source)]
    assert len(filler_names) == len(set(filler_names)) and base_names.isdisjoint(filler_names)

    embedded = read_tasks(tmp_path / "first" / "embedded.jsonl")
    audit = next(task for task in embedded if task.type == "T6" and task.k == 5)
    # An experiment can prepare a task with a fresh cache.
    repo = prepare_workdir(audit, tmp_path / "trial" / "audit")
    for patch in audit.meta["patch"]:
        source = tree[patch["file"]].decode()
        assert sum(data.count(patch["old"].encode()) for data in tree.values()) == 1
        assert (repo / patch["file"]).read_text(encoding="utf-8") == source.replace(patch["old"], patch["new"], 1)
    assert all((repo / path).read_bytes() == source for path, source in filler.items())
    check = run_test_process([sys.executable, "-B", "-c", """
import importlib
import pkgutil

import pytest
import shop

for module in pkgutil.walk_packages(shop.__path__, shop.__name__ + "."):
    importlib.import_module(module.name)
raise SystemExit(pytest.main(["-q", "-p", "no:cacheprovider", "tests/test_visible.py"]))
"""], cwd=repo, env={"PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"},
                           capture_output=True, text=True, timeout=15, encoding="utf-8")
    assert check.returncode == 0, check.stdout + check.stderr

    ambiguous = replace(audit, embedding=None, repo_tokens=base, meta={
        "patch": [{"file": "shop/context.py", "old": "\n", "new": " "}]
    })
    with pytest.raises(ValueError, match="Expected one patch match"):
        embed_tasks([ambiguous], target, 321, tmp_path / "first")
