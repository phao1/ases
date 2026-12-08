import ast
import json
import sys
from pathlib import Path

import pytest

from ases.agents.isolation import run_test_process
from ases.bench.synth.generator import RepoMeta, generate


def _tree(root: Path) -> dict[str, bytes]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in root.rglob("*")
        if path.is_file()
    }


@pytest.fixture
def small_repo(tmp_path: Path) -> tuple[Path, RepoMeta]:
    repo = tmp_path / "shop_repo"
    return repo, generate(1001, 8000, repo)


def test_generation_is_deterministic(small_repo: tuple[Path, RepoMeta], tmp_path: Path) -> None:
    first, meta = small_repo
    second = tmp_path / "another_repo"
    assert generate(1001, 8000, second) == meta
    assert _tree(first) == _tree(second)
    assert json.loads((first / ".synth_meta.json").read_text(encoding="utf-8")) == meta.to_dict()


@pytest.mark.parametrize("target", (8000, 42000))
def test_generated_source_size(target: int, tmp_path: Path) -> None:
    meta = generate(1001, target, tmp_path)
    estimated = {
        path.relative_to(tmp_path).as_posix(): int(len(path.read_text(encoding="utf-8")) / 3.2)
        for path in tmp_path.rglob("*.py")
    }
    assert meta.files == estimated
    assert meta.actual_tokens == sum(estimated.values())
    assert 0.9 * target <= meta.actual_tokens <= 1.1 * target


def test_chains_and_distractors(small_repo: tuple[Path, RepoMeta]) -> None:
    repo, meta = small_repo
    domain_modules = set(meta.modules) - {"config", "context"}
    assert 12 <= len(domain_modules) <= 30
    assert len(meta.chains) == 14
    assert {chain["k"] for chain in meta.chains} == set(range(2, 9))
    assert len(meta.filler_tests) == 4

    rates = set()
    functions: dict[str, set[str]] = {}
    for module in domain_modules:
        tree = ast.parse((repo / "shop" / f"{module}.py").read_text(encoding="utf-8"))
        functions[module] = {node.name for node in tree.body if isinstance(node, ast.FunctionDef)}
        for node in tree.body:
            if isinstance(node, ast.Assign) and any(
                isinstance(target, ast.Name) and target.id == "RATE" for target in node.targets
            ):
                rates.add(ast.literal_eval(node.value))
    assert len(rates) >= 3

    for chain in meta.chains:
        modules = {symbol.split(".")[0] for symbol in chain["steps"]}
        assert len(chain["steps"]) == len(modules) == chain["k"]
        assert set(chain["files"]) == {f"shop/{module}.py" for module in modules}
        symbols = [chain["entry"], *chain["steps"]]
        for index, qualified in enumerate(symbols):
            module, name = qualified.split(".")
            assert name in functions[module]
            assert meta.call_graph[qualified] == symbols[index + 1:index + 2]
        legacy = chain["steps"][0].split(".")[1] + "_legacy"
        assert any(legacy in functions[module] for module in domain_modules - modules)


def test_generated_package_imports_and_visible_tests_pass(small_repo: tuple[Path, RepoMeta]) -> None:
    repo, _ = small_repo
    imports = run_test_process(
        [sys.executable, "-B", "-c", """
import importlib
import pkgutil
import shop

for module in pkgutil.iter_modules(shop.__path__):
    importlib.import_module(f"shop.{module.name}")
"""],
        cwd=repo, env={}, text=True, capture_output=True, timeout=10, encoding="utf-8",
    )
    assert imports.returncode == 0, imports.stderr
    visible = run_test_process(
        [sys.executable, "-B", "-m", "pytest", "-q"], cwd=repo,
        env={"PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"},
        text=True, capture_output=True, timeout=10, encoding="utf-8",
    )
    assert visible.returncode == 0, visible.stdout + visible.stderr
