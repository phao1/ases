"""Build the S0 task suite and prepare isolated copies of its starting repo."""

from __future__ import annotations

import errno
import json
import shutil
import sys
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory

from ases.agents.isolation import run_test_process

from .._patches import Patch as _Patch, apply_patches, patched_files
from ..real import copy_tree, verified_source
from ..schema import SYNTHDOCS_TYPES, Task
from ._filler import HelperCheck
from ._model import EU_REGIONS, Case, Chain, Promotion, Symbol, sample_case
from .generator import _Repository, _build_repo, _shop_imports, generate

_EDIT_INSTRUCTION = "Edit the code in place. Keep all tests in `tests/` passing."
_AUDIT_PROMPT = (
    "Some helper functions or classes in package `shop` were changed so their implementation "
    "no longer matches their docstring or the behavior of their identical siblings. Inspect "
    "the filler helpers (`format_*_line`, `validate_*_reference`, `collect_*_quantities`, "
    "`summarize_*`, and `*Limit` classes). You cannot execute code. Find all of them. "
    "Finish with a final line `ANSWER=<comma-separated list of module.name>` "
    "(use `module.ClassName` for a class), for example "
    "`ANSWER=tax.format_daily_tax_record_line, fees.WeeklyChargeLimit`."
)
_EXECUTE_CASES = '''
import importlib
import json
import sys

from shop.context import Context

answers = []
for qualified, case in json.load(sys.stdin):
    module, name = qualified.split(".")
    entry = getattr(importlib.import_module(f"shop.{module}"), name)
    answers.append(entry(case["amount"], Context(**case["ctx"])))
json.dump(answers, sys.stdout)
'''


def _patch(symbol: Symbol, old: str, new: str) -> _Patch:
    return {"file": symbol.file, "old": old, "new": new}


def _bug_patch(symbol: Symbol, source: str, fault: tuple[str, str]) -> dict[str, list[_Patch]]:
    old, new = fault
    if source.count(old) != 1:
        raise ValueError(f"Expected a unique fault location in {symbol.qualified}")
    broken = source.replace(old, new, 1)
    return {
        "patch": [_patch(symbol, source, broken)],
        "reference_patch": [_patch(symbol, broken, source)],
    }


def _clean_repo(
    work_dir: Path, seed: int, tokens: int, *, project: _Repository | None = None
) -> Path:
    cached = work_dir / "repos" / f"{seed}-{tokens}"
    return _cache_repo(cached, project.write if project is not None else lambda p: generate(seed, tokens, p))


def _cache_repo(cached: Path, write: Callable[[Path], object]) -> Path:
    manifest = cached / ".synth_meta.json"
    if manifest.is_file():
        return cached

    cached.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".building-", dir=cached.parent) as temp:
        staged = Path(temp) / "repo"
        write(staged)
        try:
            staged.rename(cached)
        except OSError as exc:
            if exc.errno not in (errno.EEXIST, errno.ENOTEMPTY) or not manifest.is_file():
                raise
    return cached


def _patched_files(task: Task, repo: Path, *, include_reference: bool = False) -> dict[Path, str]:
    """Evaluate each exact replacement in sequence, without writing the source files."""
    patches = list(task.meta.get("patch", []))
    if include_reference:
        patches.extend(task.meta.get("reference_patch", []))
    return patched_files(repo, patches, label=task.id)


def prepare_workdir(task: Task, dest: Path, *, omit: tuple[Path, ...] = ()) -> Path:
    """Prepare a fresh checkout at dest, using dest.parent as the work directory."""
    if task.repo is not None and task.repo.get("kind") == "path":
        from ases.repository import copy_snapshot, tree_sha256

        dest.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix=".preparing-", dir=dest.parent) as temp:
            staged = Path(temp) / "repo"
            copy_snapshot(Path(task.repo["path"]), staged, omit=omit)
            if tree_sha256(staged) != task.repo["tree_sha256"]:
                raise ValueError("Pristine repository tree SHA-256 mismatch")
            staged.rename(dest)
        return dest
    is_real = task.repo is not None and task.repo.get("kind") == "real"
    if is_real:
        repo = verified_source(task.repo)
        dest.parent.mkdir(parents=True, exist_ok=True)
    elif task.type in SYNTHDOCS_TYPES:
        from ..synthdocs import generate as generate_synthdocs

        suite = (task.repo or {}).get("suite", "dev")
        if suite not in {"dev", "cross"}:
            raise ValueError(f"Unknown SynthDocs suite {suite!r}")
        prefix = "synthdocs" if suite == "dev" else f"synthdocs-{suite}"
        cached = dest.parent / "repos" / f"{prefix}-{task.repo_seed}-{task.repo_tokens}"
        repo = _cache_repo(cached, lambda path: generate_synthdocs(task.repo_seed, task.repo_tokens, path, suite=suite))
    elif task.embedding is None:
        repo = _clean_repo(dest.parent, task.repo_seed, task.repo_tokens)
    else:
        from .embed import embedded_repo
        if (task.repo or {}).get("kind") == "synth-edit":
            repo = embedded_repo(dest.parent, task.repo_seed, task.repo_tokens, task.embedding, edits=True)
        else:
            repo = embedded_repo(dest.parent, task.repo_seed, task.repo_tokens, task.embedding)
    with TemporaryDirectory(prefix=".preparing-", dir=dest.parent) as temp:
        staged = Path(temp) / "repo"
        if is_real:
            copy_tree(repo, staged)
        else:
            shutil.copytree(repo, staged, ignore=shutil.ignore_patterns(
                "__pycache__", ".pytest_cache", ".env", ".env.*", "_hidden", ".synth_meta.json",
            ))
        apply_patches(staged, task.meta.get("patch", []), label=task.id)
        staged.rename(dest)
    return dest


def _read_tasks(
    seed: int, tokens: int, by_size: dict[int, list[Chain]], rng: Random, repo: Path
) -> list[Task]:
    tasks: list[Task] = []
    calls: list[tuple[str, dict]] = []
    expected: list[int] = []
    amounts = iter(rng.sample(range(4_000, 9_000), 12))
    for k in (2, 4, 6, 8):
        for index in range(3):
            chain = by_size[k][index % len(by_size[k])]
            tier = "gold" if index % 2 == 0 else rng.choice(("basic", "silver"))
            case = sample_case(rng, next(amounts), tier=tier, region=rng.choice(EU_REGIONS))
            entry = chain.entry.qualified
            call = f"shop.{entry}(amount={case.amount}, ctx={case.context_source()})"
            inputs = asdict(case)
            tasks.append(Task(
                id=f"s0-t2-k{k}-{index + 1:02}", type="T2", k=k,
                repo_seed=seed, repo_tokens=tokens, tools_mode="readonly",
                prompt=(
                    "In the repository in the current directory (package `shop`), consider calling "
                    f"`{call}`. You cannot execute code. Determine the result by reading the source. "
                    "Finish with a final line `ANSWER=<integer>`."
                ),
                meta={"chain": chain.metadata(), "input": inputs},
            ))
            calls.append((entry, inputs))
            expected.append(chain.evaluate(case))

    result = run_test_process([sys.executable, "-B", "-c", _EXECUTE_CASES], repo, input=json.dumps(calls),
                              encoding="utf-8", errors="replace", capture_output=True, check=True, timeout=30)
    answers = json.loads(result.stdout)
    assert answers == expected, "Executed shop disagrees with the chain simulation"
    for task, answer in zip(tasks, answers, strict=True):
        task.answer = answer
    return tasks


def _local_task(seed: int, tokens: int, index: int, helper: HelperCheck) -> Task:
    target = helper.symbol.qualified
    source = _shop_imports([helper.symbol.module]) + "\n\n" + helper.test_source(visible=False)
    return Task(
        id=f"s0-t1-k1-{index:02}", type="T1", k=1, repo_seed=seed, repo_tokens=tokens,
        prompt=(
            f"The visible test `tests/test_visible.py::{helper.test_name}` fails for "
            f"`shop.{target}`. Fix that helper to match its documented behavior. {_EDIT_INSTRUCTION}"
        ),
        hidden_tests={"test_helper.py": source},
        meta={**_bug_patch(helper.symbol, helper.source, helper.fault), "bug_symbol": target},
    )


def _entry_assertions(chain: Chain, cases: tuple[Case, ...], promo: Promotion | None = None) -> str:
    lines: list[str] = []
    for case in cases:
        lines.append(f"    ctx = {case.context_source()}")
        call = f"{chain.entry.qualified}({case.amount}, ctx"
        expected = chain.evaluate(case)
        lines.append(f"    assert {call}) == {expected}")
        if promo is not None:
            lines.append(f"    assert {call}, promo={promo.code!r}) == {chain.evaluate(case, promo)}")
            lines.append(f"    assert {call}, promo='expired') == {expected}")
    return "\n".join(lines) + "\n"


def _deep_bug_task(seed: int, tokens: int, chain: Chain, rng: Random) -> Task:
    step = chain.steps[-1]
    fault = step.adjustment.fault
    assert fault is not None
    entry_cases = (
        sample_case(rng, rng.randint(200, 550), tier="gold"),
        sample_case(rng, rng.randint(900, 1500), tier="silver", region="DE"),
        sample_case(rng, rng.randint(4700, 5500), tier="basic", region="CA"),
    )
    step_case = sample_case(rng, rng.randint(700, 1400))
    step_expected = step.adjustment.apply(step_case.amount, step_case.ctx)
    source = (
        _shop_imports([chain.entry.module, step.symbol.module])
        + "from shop.context import Context\n\n\n"
        + "def test_entry_cases() -> None:\n"
        + _entry_assertions(chain, entry_cases)
        + "\n\ndef test_step() -> None:\n"
        + f"    ctx = {step_case.context_source()}\n"
        + f"    assert {step.symbol.qualified}({step_case.amount}, ctx) == {step_expected}\n"
    )
    return Task(
        id=f"s0-t4-k{chain.k}-01", type="T4", k=chain.k, repo_seed=seed, repo_tokens=tokens,
        prompt=(
            f"The visible test `tests/test_visible.py::test_{chain.entry.name}` fails for "
            f"`shop.{chain.entry.qualified}`. Find and repair the bug in its calculation. "
            f"{_EDIT_INSTRUCTION}"
        ),
        hidden_tests={"test_pipeline.py": source},
        meta={
            **_bug_patch(step.symbol, chain.functions()[step.symbol], fault),
            "chain": chain.metadata(),
            "bug_symbol": step.symbol.qualified,
        },
    )


def _feature_task(seed: int, tokens: int, chain: Chain, rng: Random) -> Task:
    promo = Promotion(chain.k - 2, f"SAVE{rng.randint(10, 99)}", rng.randint(125, 250))
    target = chain.steps[promo.step_index].symbol.qualified
    clean = chain.functions()
    reference = [
        _patch(symbol, clean[symbol], updated)
        for symbol, updated in chain.functions(promo).items()
        if clean[symbol] != updated
    ]
    cases = (
        sample_case(rng, rng.randint(600, 1300), tier="gold"),
        sample_case(rng, rng.randint(3600, 3900), tier="silver", region="FR"),
    )
    source = (
        "from inspect import Parameter, signature\n\n"
        + _shop_imports([chain.entry.module])
        + "from shop.context import Context\n\n\n"
        + "def test_promo() -> None:\n"
        + _entry_assertions(chain, cases, promo)
        + f'    parameter = signature({chain.entry.qualified}).parameters["promo"]\n'
        + "    assert parameter.kind is Parameter.KEYWORD_ONLY\n"
    )
    return Task(
        id=f"s0-t3-k{chain.k}-01", type="T3", k=chain.k, repo_seed=seed, repo_tokens=tokens,
        prompt=(
            "Add a keyword-only parameter `promo: str | None = None` to "
            f"`shop.{chain.entry.qualified}` and pass it down the call chain to `shop.{target}`. "
            f'When `promo == "{promo.code}"`, that step must subtract {promo.cents_off} from '
            "`amount` right before returning, passing the adjusted amount to its successor. "
            f"Preserve the existing behavior for other promo values. {_EDIT_INSTRUCTION}"
        ),
        hidden_tests={"test_promo.py": source},
        meta={"chain": chain.metadata(), "reference_patch": reference},
    )


def _audit_tasks(seed: int, tokens: int, project: _Repository, rng: Random) -> list[Task]:
    modules = [module for module in project.meta.modules if module in project.filler_blocks]
    if len(modules) < 5:
        raise ValueError("Audit tasks require filler helpers in at least five modules")

    tasks: list[Task] = []
    for count in (1, 3, 5):
        # Each audit takes one module from each equally sized slice of the module list.
        bands = [
            modules[i * len(modules) // count : (i + 1) * len(modules) // count]
            for i in range(count)
        ]
        for band in bands:
            rng.shuffle(band)
        for index in range(4):
            patches: list[_Patch] = []
            violations: list[str] = []
            for band in bands:
                module = band[index % len(band)]
                block = rng.choice(project.filler_blocks[module])
                symbol, old, new = block.audit_change(module, rng.choice(block.mutations))
                if project.sources[symbol.file].count(old) != 1:
                    raise ValueError(f"Expected one audit patch match for {symbol.qualified}")
                patches.append(_patch(symbol, old, new))
                violations.append(symbol.qualified)
            tasks.append(Task(
                id=f"s0-t6-m{count}-{index + 1:02}", type="T6", k=count,
                repo_seed=seed, repo_tokens=tokens, tools_mode="readonly", prompt=_AUDIT_PROMPT,
                meta={"patch": patches, "violations": sorted(violations)},
            ))
    return tasks


def make_tasks(seed: int, target_tokens: int, work_dir: Path) -> list[Task]:
    """Build the S0 tasks and verify each read-only answer against executable code."""
    project = _build_repo(seed, target_tokens)
    repo = _clean_repo(work_dir, seed, target_tokens, project=project)
    rng = Random(seed)
    by_size: dict[int, list[Chain]] = {}
    for chain in project.chains:
        by_size.setdefault(chain.k, []).append(chain)

    tasks = _read_tasks(seed, target_tokens, by_size, rng, repo)
    tasks.extend(
        _local_task(seed, target_tokens, index, helper)
        for index, helper in enumerate(project.helpers, 1)
    )
    tasks.extend(_feature_task(seed, target_tokens, by_size[k][0], rng) for k in (3, 4, 6, 8))
    bug_chains = (by_size[4][1], by_size[5][0], by_size[6][1], by_size[8][1])
    tasks.extend(_deep_bug_task(seed, target_tokens, chain, rng) for chain in bug_chains)
    tasks.extend(_audit_tasks(seed, target_tokens, project, Random(seed * 7919 + 6)))
    return tasks
