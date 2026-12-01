"""Benchmark data contracts shared by the generator, runners, grader, and report."""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Iterable, Literal

TaskType = Literal["T1", "T2", "T3", "T4", "T6"]
QA_TYPES: tuple[TaskType, ...] = ("T2", "T6")
ToolsMode = Literal["readonly", "full"]
Group = Literal["A", "B", "B0", "C", "D"]


@dataclass
class Task:
    id: str                       # e.g. "s0-t2-k4-01"
    type: TaskType
    repo_seed: int                # SynthShop seed; repo is regenerated from it
    repo_tokens: int              # target size used when generating the repo
    prompt: str                   # what the agent/system is asked
    tools_mode: ToolsMode = "full"
    k: int = 0                    # number of modules the evidence/bug chain spans
    answer: int | None = None     # T2: exact integer answer
    hidden_tests: dict[str, str] = field(default_factory=dict)  # T1/T3/T4: relpath -> source
    meta: dict = field(default_factory=dict)  # chain, injected bug, target symbols, ...


@dataclass
class RunResult:
    task_id: str
    group: str
    run_id: str
    success: bool
    answer_text: str = ""
    secs: float = 0.0
    cost_usd: float = 0.0
    n_calls: int = 0
    max_prompt_tokens: int = 0
    rejected_calls: int = 0
    error: str = ""
    meta: dict = field(default_factory=dict)


def write_jsonl(path: Path, rows: Iterable[object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w") as f:
        for row in rows:
            f.write(json.dumps(asdict(row) if hasattr(row, "__dataclass_fields__") else row,
                               ensure_ascii=False, sort_keys=True) + "\n")


def read_tasks(path: Path) -> list[Task]:
    return [Task(**json.loads(line)) for line in path.read_text().splitlines() if line.strip()]


def read_results(path: Path) -> list[RunResult]:
    return [RunResult(**json.loads(line)) for line in path.read_text().splitlines() if line.strip()]
