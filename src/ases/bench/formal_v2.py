"""Freeze and verify the public inputs to a formal v2 experiment."""

from __future__ import annotations

import json
import re
import secrets
from collections import Counter
from dataclasses import dataclass, replace
from hashlib import sha256
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory

from ases import config
from ases.agents.kernels import KernelSelection
from ases.core.techniques import Techniques
from ases.gateway.chat import estimate_prompt
from ases.models import ModelProfile
from ases.platform import atomic_replace, rmtree, run_git

from .protocol import Protocol, _field, _number, exp_dir, parse_protocol
from .report import write_markdown
from .runners import RunPlan, _run_id, run_techniques, whole_repo_prompt
from .schema import Task, TaskType, read_tasks, write_jsonl
from .synth.tasks import make_tasks, prepare_workdir
from .synthdocs.cross_tasks import make_cross_tasks

QA_KINDS: tuple[TaskType, ...] = ("T2", "T6", "T7", "T8")
EDIT_KINDS: tuple[TaskType, ...] = ("T1", "T3", "T4")
GROUPS = ("C", "B", "B0", "C1")
EDIT_GROUPS = ("C", "B")
TASK_MIX: dict[TaskType, int] = {"T2": 12, "T6": 12, "T7": 8, "T8": 8, **dict.fromkeys(EDIT_KINDS, 4)}
FAMILIES = {
    "qa": {"types": list(QA_KINDS), "groups": list(GROUPS)},
    "edit": {"types": list(EDIT_KINDS), "groups": list(EDIT_GROUPS), "comparison": list(EDIT_GROUPS)},
}
PRIMARY = (("C", "B"), ("C", "B0"))
SECONDARY = (("C", "C1"), ("C1", "B"))
DECISION = {"epsilon": 0.03, "confidence": 0.95, "n_boot": 10_000, "bootstrap_seed": 20261202,
            "min_pairs": 30, "max_infra_fraction": 0.05}
DECISION_RULE = {
    "primary": "intersection-union", "interval": "paired stratified percentile bootstrap, two-sided",
    "unit": ["seed", "task_id"], "strata": ["seed", "task_type"],
    "validity_gates": ["completeness", "infra_fraction", "window_compliance", "cross_window", "integrity"],
}
STOP_RULES = {"budget_scope": "equal per-seed share for priced models", "retry": "infra on resume",
              "sample": "fixed cells, no interim efficacy stopping"}
CORE_CAPS = (100, 0.6)
LOCAL_KERNELS = ("pi", "opencode")


@dataclass(frozen=True)
class SourceRevision:
    commit: str
    tree: str


def _git(*args: str) -> str | None:
    result = run_git(*args, cwd=config.REPO_ROOT, capture_output=True, encoding="utf-8", errors="replace")
    return result.stdout.strip() if result.returncode == 0 else None


def source_tree(commit: str) -> str | None:
    if re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", commit):
        return _git("rev-parse", "--verify", f"{commit}:src")
    return None


def verify_source(expected: str | None = None) -> SourceRevision:
    commit = _git("rev-parse", "--verify", "HEAD^{commit}")
    tree = source_tree(commit) if commit is not None else None
    if tree is None or not (config.REPO_ROOT / "src").is_dir():
        raise ValueError("Formal acceptance requires a Git checkout with a committed src/ tree")
    status = _git("status", "--porcelain", "--untracked-files=all", "--", "src/")
    if status is None:
        raise ValueError("Unable to verify the src/ working tree")
    if status:
        raise ValueError("src/ has uncommitted changes")
    if expected is not None and tree != expected:
        raise ValueError("src/ tree differs from the frozen source tree")
    return SourceRevision(commit, tree)


def model_hash(profile: ModelProfile) -> str:
    return sha256(profile.model.encode("utf-8")).hexdigest()


def _conditions() -> tuple[tuple[str, TaskType], ...]:
    return tuple((group, kind) for kind in TASK_MIX for group in (GROUPS if kind in QA_KINDS else EDIT_GROUPS))


def _selected_techniques(requested: Techniques) -> dict[tuple[str, TaskType], Techniques]:
    selected = {}
    for group, kind in _conditions():
        task = Task("techniques", kind, 0, 0, "")
        options = replace(requested, consult=requested.consult if group == "C" else "off",
                          sweep="on" if (requested.sweep == "on" and group == "C" and kind in QA_KINDS) else "off")
        effective = run_techniques(options, group, task)
        selected[group, kind] = replace(
            effective,
            recursive="on" if group == "C" and effective.recursive == "on" else "off",
            resolve="on" if group == "C" and effective.protocol == "v2" and effective.resolve == "on" else "off",
            split="static" if effective.split == "auto" else effective.split,
        )
    return selected


def _task_files(seeds: tuple[int, ...]) -> dict[str, str]:
    return {str(seed): (exp_dir(Path(), seed) / "tasks.jsonl").as_posix() for seed in seeds}


@dataclass(frozen=True)
class FrozenProtocol:
    settings: Protocol
    src_tree: str
    plan: RunPlan
    context_window: int
    kernel_name: str
    kernel_version: str
    isolation: str
    concurrency: int
    accept_estimated: bool
    task_files: dict[str, str]

    @property
    def root(self) -> Path:
        return self.settings.path.parent

    def read_seed(self, seed: int) -> tuple[Path, list[Task]]:
        path = self.root / self.task_files[str(seed)]
        if not path.is_file():
            raise ValueError(f"Seed {seed} task file is missing")
        if sha256(path.read_bytes()).hexdigest() != self.settings.task_sha256[str(seed)]:
            raise ValueError(f"Seed {seed} task SHA-256 mismatch")
        tasks = read_tasks(path)
        if Counter(task.type for task in tasks) != TASK_MIX or len({task.id for task in tasks}) != len(tasks):
            raise ValueError(f"Seed {seed} task file differs from the registered task mix")
        return path, tasks


def load_frozen(root: Path) -> FrozenProtocol:
    path = root / "protocol.json"
    raw = path.read_bytes()
    fingerprint = sha256(raw).hexdigest()
    if fingerprint != (root / "protocol.sha256").read_text(encoding="ascii").strip():
        raise ValueError("Frozen protocol SHA-256 mismatch")
    settings = parse_protocol(path, raw)
    data = json.loads(raw)
    if _field(data, "schema_version", int) != 2 or settings.name != "ecc-v2":
        raise ValueError("Expected an ecc-v2 protocol with schema_version 2")
    if (settings.primary != PRIMARY or settings.secondary != SECONDARY or settings.groups != GROUPS
            or settings.task_types != tuple(TASK_MIX) or data.get("task_mix") != TASK_MIX
            or data.get("families") != FAMILIES):
        raise ValueError("Invalid formal task families or comparisons")
    if data.get("decision_rule") != DECISION_RULE or any(data.get(key) != value for key, value in DECISION.items()):
        raise ValueError("Invalid formal decision rule")

    task_files = _field(data, "task_files", dict)
    if (task_files != _task_files(settings.seeds) or set(settings.task_sha256) != set(task_files)
            or any(not re.fullmatch("[0-9a-f]{64}", digest) for digest in settings.task_sha256.values())):
        raise ValueError("Invalid frozen task file paths or SHA-256 hashes")
    src_tree = _field(data, "src_tree", str)
    model_id = _field(data, "model_id_sha256", str)
    if (any(not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", value) for value in (src_tree, settings.code_commit))
            or not re.fullmatch("[0-9a-f]{64}", model_id)):
        raise ValueError("Invalid source or model hash")
    context_window = _field(data, "context_window", int)
    kernel = _field(data, "kernel", dict)
    kernel_name, kernel_version = _field(kernel, "name", str), _field(kernel, "version", str)
    isolation = _field(data, "isolation", str)
    if kernel_name not in LOCAL_KERNELS or not kernel_version or isolation not in {"none", "bwrap"}:
        raise ValueError("Invalid frozen kernel or isolation")
    if not 0 < settings.repo_tokens < settings.big_window <= context_window:
        raise ValueError("Frozen windows exceed the model context window or leave no room for B0 output")

    stop = _field(data, "stop_rules", dict)
    concurrency = _field(stop, "concurrency", int)
    calls, usd = _field(stop, "core_calls", int), _number(stop, "core_usd")
    if (any(stop.get(key) != value for key, value in STOP_RULES.items())
            or concurrency < 1 or calls < 1 or min(usd, settings.budget_usd) < 0):
        raise ValueError("Invalid formal stop rules")
    conditions = _field(data, "techniques", dict)
    expected = {f"{group}/{kind}": (group, kind) for group, kind in _conditions()}
    switches = Techniques.options().keys()
    if conditions.keys() != expected.keys() or any(
        not isinstance(entry, dict) or entry.keys() != switches or "auto" in entry.values()
        for entry in conditions.values()
    ):
        raise ValueError("All formal techniques must be resolved for each registered condition")
    techniques = {expected[key]: Techniques.parse(value) for key, value in conditions.items()}
    for (group, _), selected in techniques.items():
        if selected.recursive == "on" and group != "C":
            raise ValueError("Formal recursive=on requires group C")
        if selected.resolve == "on" and (group != "C" or selected.protocol != "v2"):
            raise ValueError("Formal resolve=on requires group C with protocol=v2")
    plan = RunPlan(techniques, fingerprint, model_id, (calls, usd))
    return FrozenProtocol(settings, src_tree, plan, context_window, kernel_name, kernel_version,
                          isolation, concurrency, _field(data, "accept_estimated", bool), task_files)


def _new_seeds(count: int) -> tuple[int, ...]:
    seeds: dict[int, None] = {}
    while len(seeds) < count:
        seeds[secrets.randbits(63)] = None
    return tuple(seeds)


def seed_tasks(seed: int, target: int, work: Path) -> list[Task]:
    tasks = make_tasks(seed, target, work)
    # Sample two T7 and two T8 tasks in each of four derived cross-document repositories.
    cross = make_cross_tasks(seed * 4, target)
    rng = Random(seed)
    for repo_seed in range(seed * 4, seed * 4 + 4):
        for kind in ("T7", "T8"):
            tasks.extend(rng.sample([task for task in cross if task.repo_seed == repo_seed and task.type == kind], 2))
    return sorted(tasks, key=lambda task: (task.type not in QA_KINDS, task.type, task.id))


def _check_b0(tasks: list[Task], workdir: Path, profile: ModelProfile, small: int, big: int) -> None:
    for task in tasks:
        if task.type not in QA_KINDS:
            continue
        prepare_workdir(task, workdir)
        try:
            whole = whole_repo_prompt(task, workdir, big, profile, all_sources=True)
            if whole.skipped_files:
                raise ValueError(f"B0 would skip source files for {task.id}")
            if whole.content is not None:
                prompt = estimate_prompt({"messages": [{"role": "user", "content": whole.content}]})
                if small < prompt <= big - whole.max_output:
                    continue
            raise ValueError(f"B0 prompt for {task.id} does not fit the estimated window gap "
                             "(adjust --small, --big or --repo-tokens)")
        finally:
            rmtree(workdir)


def freeze(root: Path, *, source: SourceRevision, profile: ModelProfile, kernel: KernelSelection, isolation: str,
           small: int, big: int, target: int, seed_count: int, reps: int, techniques: Techniques,
           budget: float, concurrency: int, accept_estimated: bool, ablation_sha256: str | None) -> FrozenProtocol:
    path = root / "protocol.json"
    if path.exists():
        raise ValueError(f"A formal protocol already exists in {root}")
    if techniques.consistency != "auto":
        raise ValueError("The consistency experiment is unavailable in formal-v2")
    conditions = _selected_techniques(techniques)
    seeds = _new_seeds(seed_count)
    task_files = _task_files(seeds)
    hashes = {}
    with TemporaryDirectory(prefix=".formal-", dir=root) as stage:
        staging = Path(stage)
        for seed in seeds:
            work = staging / "gen"
            tasks = seed_tasks(seed, target, work)
            _check_b0(tasks, work / "b0", profile, small, big)
            for task in tasks:
                _run_id("C", task, 0)
            task_path = staging / task_files[str(seed)]
            write_jsonl(task_path, tasks)
            hashes[str(seed)] = sha256(task_path.read_bytes()).hexdigest()
            rmtree(work)

        data = {
            "schema_version": 2, "name": "ecc-v2", "code_commit": source.commit, "src_tree": source.tree,
            "model_id_sha256": model_hash(profile), "context_window": profile.context_window,
            "kernel": {"name": kernel.name, "version": kernel.version}, "isolation": isolation,
            "small_window": small, "big_window": big, "repo_tokens": target, "seeds": seeds, "reps": reps,
            "groups": GROUPS, "task_types": list(TASK_MIX), "task_mix": TASK_MIX, "families": FAMILIES,
            "task_files": task_files, "task_sha256": hashes, "primary": PRIMARY, "secondary": SECONDARY,
            **DECISION, "decision_rule": DECISION_RULE, "accept_estimated": accept_estimated,
            "techniques": {f"{group}/{kind}": choice.to_dict() for (group, kind), choice in conditions.items()},
            "ablation_report_sha256": ablation_sha256, "budget_usd": budget,
            "stop_rules": {**STOP_RULES, "concurrency": concurrency, "core_calls": CORE_CAPS[0],
                           "core_usd": CORE_CAPS[1]},
        }
        draft = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
        write_markdown(staging / path.name, draft)
        write_markdown(staging / "protocol.sha256", sha256(draft.encode("utf-8")).hexdigest() + "\n")
        checked = load_frozen(staging)
        for seed in seeds:
            checked.read_seed(seed)
        verify_source(source.tree)
        for seed in seeds:
            exp_dir(staging, seed).rename(exp_dir(root, seed))
        atomic_replace(staging / "protocol.sha256", root / "protocol.sha256")
        (staging / path.name).rename(path)
    return load_frozen(root)
