"""Benchmark data contracts shared by the generator, runners, grader, and report."""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import BinaryIO, Iterable, Iterator, Literal

TaskType = Literal["T1", "T2", "T3", "T4", "T6", "T7", "T8", "R4", "R6", "U1", "U2"]
SYNTHDOCS_TYPES: tuple[TaskType, ...] = ("T7", "T8")
QA_TYPES: tuple[TaskType, ...] = ("T2", "T6", *SYNTHDOCS_TYPES, "R6", "U2")
ToolsMode = Literal["readonly", "full"]
Group = Literal["A", "B", "B0", "C", "C1", "D", "R"]
QA_ONLY_GROUPS = frozenset({"B0", "R"})


@dataclass(frozen=True)
class Embedding:
    base_tokens: int
    seed: int


@dataclass
class Task:
    id: str                       # e.g. "s0-t2-k4-01"
    type: TaskType
    repo_seed: int                # source or mutation seed
    repo_tokens: int              # synthetic target or real source estimate
    prompt: str                   # what the agent/system is asked
    tools_mode: ToolsMode = "full"
    k: int = 0                    # number of modules the evidence/bug chain spans
    answer: int | None = None     # T2/T8: exact integer answer
    hidden_tests: dict[str, str] = field(default_factory=dict)  # T1/T3/T4: relpath -> source
    meta: dict = field(default_factory=dict)  # chain, injected bug, target symbols, ...
    embedding: Embedding | None = None  # regenerate a larger repo without changing the base task
    repo: dict | None = None      # source identity for SynthDocs, real or user repository tasks


@dataclass
class RunResult:
    task_id: str
    group: str
    run_id: str
    success: bool | None          # None for a task without a grading decision
    answer_text: str = ""
    secs: float = 0.0
    cost_usd: float = 0.0
    n_calls: int = 0
    max_prompt_tokens: int = 0
    rejected_calls: int = 0
    error: str = ""
    meta: dict = field(default_factory=dict)


def complete_records(stream: BinaryIO, *, repair_tail: bool = False) -> Iterator[dict]:
    """Read complete records and optionally repair an interrupted final append."""
    for line in stream:
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except (json.JSONDecodeError, UnicodeDecodeError):
            if line.endswith(b"\n"):
                raise
            if repair_tail:
                stream.truncate(stream.tell() - len(line))
            break
        if repair_tail and not line.endswith(b"\n"):
            stream.write(b"\n")
        yield record


def write_jsonl(path: Path, rows: Iterable[object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as f:
        for row in rows:
            data = asdict(row) if hasattr(row, "__dataclass_fields__") else row
            if isinstance(row, Task):
                if row.embedding is None:
                    del data["embedding"]
                if row.repo is None:
                    del data["repo"]
            f.write(json.dumps(data, ensure_ascii=False, sort_keys=True) + "\n")


def read_tasks(path: Path) -> list[Task]:
    tasks = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            data = json.loads(line)
            if data.get("embedding") is not None:
                data["embedding"] = Embedding(**data["embedding"])
            tasks.append(Task(**data))
    return tasks


def read_results(path: Path) -> list[RunResult]:
    return [RunResult(**json.loads(line)) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
