"""Generate the embedded edit suite and its dispersed interface callers."""

from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import dataclass, replace
from pathlib import Path
from random import Random

from ases import tokens

from .._patches import Patch
from ..schema import Embedding, Task
from ._filler import HelperCheck, helper_checks
from .embed import embedded_repo
from .generator import _DOMAINS, RepoMeta, _build_repo
from .tasks import _EDIT_INSTRUCTION, _deep_bug_task, _local_task, _patched_files

EDIT_SEED = 9109
EDIT_TOKENS = 900_000
EDIT_BASE = 42_000
MAX_REPO_BYTES = 5_000_000
_TARGET = "shop/service_fees.py"
_EXPORTS = "shop/rate_book.py"
_CALLERS = (
    ("dispatch", "direct", "from shop.service_fees import {target}", "{target}", "amount, credit"),
    ("estimate", "module alias", "from shop import service_fees as fees", "fees.{target}", "amount, credit"),
    ("invoice", "import alias", "from shop.service_fees import {target} as settle", "settle", "amount, credit"),
    ("reserve", "local alias", "from shop.service_fees import {target}\n    compute = {target}", "compute",
     "credit=credit, amount=amount"),
    ("reconcile", "re-export", "from shop.rate_book import {alias}", "{alias}", "amount, credit"),
    ("settle", "aliased re-export", "from shop.rate_book import {alias} as convert", "convert",
     "amount=amount, credit=credit"),
    ("preview", "module re-export", "from shop import rate_book as rates", "rates.{alias}", "amount, credit"),
    ("confirm", "keyword arguments", "from shop.service_fees import {target}", "{target}",
     "credit=credit, amount=amount"),
)
_SUBJECTS = ("delivery", "collection", "renewal", "reservation", "restocking", "exchange", "installation", "storage")


@dataclass(frozen=True, slots=True)
class _Caller:
    path: str
    name: str
    style: str
    imports: str
    callee: str
    arguments: str

    @property
    def module(self) -> str:
        return self.path.removesuffix(".py").replace("/", ".")

    def source(self, *, revised: bool) -> str:
        parameter = ", *, surcharge_cents: int = 0" if revised else ""
        argument = ", surcharge_cents=surcharge_cents" if revised else ""
        return (f"def {self.name}(amount: int, credit: int{parameter}) -> int:\n"
                f"    {self.imports}\n"
                f"    return {self.callee}({self.arguments}{argument})\n")


@dataclass(frozen=True, slots=True)
class _Contract:
    subject: str
    callers: tuple[_Caller, ...]

    @property
    def target(self) -> str:
        return f"net_{self.subject}_fee"

    @property
    def alias(self) -> str:
        return f"quote_{self.subject}_charge"

    def source(self, *, revised: bool) -> str:
        parameter = ", *, surcharge_cents: int" if revised else ""
        amount = "amount - credit + surcharge_cents" if revised else "amount - credit"
        return (f"def {self.target}(amount: int, credit: int{parameter}) -> int:\n"
                f'    """Return the {self.subject} fee in cents, with a minimum of zero."""\n'
                f"    return max(0, {amount})\n")

    def reference_patch(self) -> list[Patch]:
        patches: list[Patch] = [{"file": _TARGET, "old": self.source(revised=False), "new": self.source(revised=True)}]
        for caller in self.callers:
            patches.append({"file": caller.path, "old": caller.source(revised=False), "new": caller.source(revised=True)})
        return patches

    def hidden_tests(self) -> dict[str, str]:
        lines = ["from inspect import Parameter, signature",
                 f"from shop.service_fees import {self.target} as fee"]
        for i, caller in enumerate(self.callers):
            lines.append(f"from {caller.module} import {caller.name} as caller_{i}")
        lines.extend(["", "",
                      "def test_required_keyword_only_surcharge():",
                      '    param = signature(fee).parameters["surcharge_cents"]',
                      "    assert param.kind is Parameter.KEYWORD_ONLY",
                      "    assert param.default is Parameter.empty",
                      "    assert fee(5, 10, surcharge_cents=7) == 2",
                      "    assert fee(5, 10, surcharge_cents=2) == 0"])
        for i, caller in enumerate(self.callers):
            surcharge = 19 + i
            lines.extend(["", "",
                          f"def test_{caller.name}():",
                          f"    assert caller_{i}(100, 25, surcharge_cents={surcharge}) == {75 + surcharge}",
                          f"    assert caller_{i}(5, 10, surcharge_cents=7) == 2",
                          f"    assert caller_{i}(100, 25) == 75"])
        return {"test_fee_contract.py": "\n".join(lines) + "\n"}


def _contracts(meta: RepoMeta) -> list[_Contract]:
    files = sorted(file for file in meta.files if file.startswith("shop/") and Path(file).stem in _DOMAINS)
    if len(files) < len(_CALLERS):
        raise ValueError("The edit suite needs at least eight domain modules")
    contracts = []
    for n, subject in enumerate(_SUBJECTS):
        contract = _Contract(subject, ())
        callers = []
        # Each caller comes from a different eighth of the sorted source paths.
        # Use the middle of each band to keep even consecutive callers apart.
        for i, (prefix, style, imports, callee, args) in enumerate(_CALLERS):
            start, end = i * len(files) // len(_CALLERS), (i + 1) * len(files) // len(_CALLERS)
            width = end - start
            path = files[start + width // 4 + n % max(1, width // 2)]
            names = {"target": contract.target, "alias": contract.alias}
            callers.append(_Caller(path, f"{prefix}_{subject}_fee", style,
                                   imports.format_map(names), callee.format_map(names), args))
        contracts.append(replace(contract, callers=tuple(callers)))
    return contracts


def _additional_helpers(seed: int, meta: RepoMeta) -> tuple[HelperCheck, ...]:
    modules = set(meta.modules)
    used = {row["target"].partition(".")[0] for row in meta.filler_tests}
    domains = {name: subject for name, subject in _DOMAINS.items() if name in modules and name not in used}
    return helper_checks(domains, Random(seed + 1))


def _manifest(repo: Path) -> RepoMeta:
    return RepoMeta(**json.loads((repo / ".synth_meta.json").read_text(encoding="utf-8")))


def add_edit_sources(repo: Path, seed: int) -> None:
    """Populate an embedded checkout before publishing it to the repo cache."""
    meta = _manifest(repo)
    additions: dict[str, list[str]] = defaultdict(list)
    additions[_TARGET].append('"""Fee calculations shared by shop operations."""\n')
    additions[_EXPORTS].append('"""Public rate quotes used by shop integrations."""\n')
    meta.modules.extend(["service_fees", "rate_book"])
    for contract in _contracts(meta):
        additions[_TARGET].append(contract.source(revised=False))
        additions[_EXPORTS].append(f"from shop.service_fees import {contract.target} as {contract.alias}\n")
        meta.call_graph[f"service_fees.{contract.target}"] = []
        for caller in contract.callers:
            additions[caller.path].append(caller.source(revised=False))
            meta.call_graph[f"{caller.module.removeprefix('shop.')}.{caller.name}"] = [f"service_fees.{contract.target}"]
    helpers = _additional_helpers(seed, meta)
    # Add the imports needed by the new visible tests without disturbing old tests.
    visible = repo / "tests/test_visible.py"
    missing = sorted({helper.symbol.module for helper in helpers}
                     - {line.removeprefix("from shop import ") for line in visible.read_text(encoding="utf-8").splitlines()
                        if line.startswith("from shop import ")})
    if missing:
        additions["tests/test_visible.py"].append("\n".join(f"from shop import {module}" for module in missing) + "\n")
    for helper in helpers:
        additions[helper.symbol.file].append(helper.source)
        additions["tests/test_visible.py"].append(helper.test_source(visible=True))
        meta.filler_tests.append(helper.metadata())
    for name, blocks in additions.items():
        path = repo / name
        original = path.read_text(encoding="utf-8") if path.exists() else ""
        source = (original + "\n\n" if original else "") + "\n\n".join(blocks)
        path.write_text(source, encoding="utf-8", newline="\n")
        meta.files[name] = tokens.estimate(source)
    meta.actual_tokens = sum(meta.files.values())
    (repo / ".synth_meta.json").write_text(json.dumps(meta.to_dict(), sort_keys=True, separators=(",", ":")) + "\n",
                                         encoding="utf-8", newline="\n")
    if sum(path.stat().st_size for path in repo.rglob("*") if path.is_file()) > MAX_REPO_BYTES:
        raise ValueError("The generated edit repo exceeds 5 MB")


def make_edit_tasks(seed: int, target: int, work_dir: Path, *, base_tokens: int = EDIT_BASE) -> list[Task]:
    embedding = Embedding(base_tokens, seed)
    repo = embedded_repo(work_dir, seed, target, embedding, edits=True)
    base = _build_repo(seed, base_tokens)
    helpers = (*base.helpers, *_additional_helpers(seed, base.meta))
    local = [_local_task(seed, target, i, helper) for i, helper in enumerate(helpers, 1)]
    rng = Random(seed)
    chains = rng.sample([chain for chain in base.chains if chain.k >= 4], 8)
    deep = [_deep_bug_task(seed, target, chain, rng) for chain in chains]
    features = []
    for contract in _contracts(_manifest(repo)):
        features.append(Task(
            "", "T3", seed, target,
            f"Change \x60shop.service_fees.{contract.target}\x60 to require a keyword-only integer "
            "\x60surcharge_cents\x60. It must return \x60max(0, amount - credit + surcharge_cents)\x60. "
            "Update every shop function that calls this fee rule to accept the keyword-only "
            "\x60surcharge_cents: int = 0\x60 and forward it. Preserve the existing caller results when "
            f"the surcharge is omitted. {_EDIT_INSTRUCTION}",
            k=len(contract.callers),
            hidden_tests=contract.hidden_tests(),
            meta={"target_symbol": f"shop.service_fees.{contract.target}",
                  "call_sites": [{"file": caller.path, "symbol": f"{caller.module}.{caller.name}", "style": caller.style}
                                 for caller in contract.callers],
                  "reference_patch": contract.reference_patch()},
        ))
    tasks = []
    for group in (local, features, deep):
        for i, task in enumerate(group, 1):
            task = replace(task, id=f"s0-900k-edit-{task.type.lower()}-{i:02}", embedding=embedding,
                           repo={"kind": "synth-edit"})
            _patched_files(task, repo, include_reference=True)
            tasks.append(task)
    return tasks
