"""Discover public benchmark suites and check their local prerequisites."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
from collections.abc import Iterator
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import get_args

from ases import config
from ases.bench.schema import QA_ONLY_GROUPS, QA_TYPES, Task, TaskType, ToolsMode, read_tasks
from ases.repository import excluded

DEFAULT_GROUPS = ("C", "B")
ESTIMATED_CALLS = {"C": 8, "C1": 8, "A": 5, "B": 5, "B0": 1, "R": 8}
_TASK_ID = re.compile(r"[A-Za-z0-9_.-]+")


def eligible(task: Task, group: str) -> bool:
    return group not in QA_ONLY_GROUPS or task.type in QA_TYPES


def _public_part(part: str) -> bool:
    folded = part.casefold().replace("-", "").replace("_", "")
    return not part.startswith(".") and not excluded(part) and not any(
        marker in folded for marker in ("heldout", "holdout")
    )


def _allowed_file(path: Path, base: Path, private: frozenset[Path]) -> bool:
    try:
        relative = path.relative_to(base)
        return (path.suffix == ".jsonl" and all(map(_public_part, relative.parts))
                and path.resolve() == path and path not in private and path.is_file())
    except (OSError, ValueError, RuntimeError):
        return False


def checked_tasks(path: Path) -> list[Task]:
    """Read a suite with enough validation to schedule unambiguous, supported runs."""
    try:
        tasks = read_tasks(path)
    except (OSError, ValueError, TypeError, AttributeError, RecursionError):
        raise ValueError("无法读取题目。请检查评测集是否按 Task 格式逐行保存。") from None
    seen: set[str] = set()
    for task in tasks:
        if (not isinstance(task.id, str) or not _TASK_ID.fullmatch(task.id) or task.id in seen
                or task.type not in get_args(TaskType) or task.tools_mode not in get_args(ToolsMode)
                or not isinstance(task.prompt, str) or not task.prompt.strip()
                or type(task.repo_seed) is not int
                or any(type(n) is not int or n < 0 for n in (task.repo_tokens, task.k))
                or task.answer is not None and type(task.answer) is not int
                or not isinstance(task.meta, dict) or not isinstance(task.hidden_tests, dict)
                or any(not isinstance(source, str) for source in task.hidden_tests.values())
                or task.embedding is not None and (type(task.embedding.seed) is not int
                                                    or type(task.embedding.base_tokens) is not int
                                                    or task.embedding.base_tokens < 1)
                or not _valid_repo(task.repo)):
            raise ValueError("评测集中有重复编号或无效题目。请检查题目编号、类型和仓库信息。")
        seen.add(task.id)
    if not tasks:
        raise ValueError("评测集没有题目。请加入题目后再试。")
    return tasks


def _valid_repo(repo: dict | None) -> bool:
    if repo is None:
        return True
    if not isinstance(repo, dict):
        return False
    kind = repo.get("kind")
    if kind in {"synthdocs", "synth-edit"}:
        return True
    digest = repo.get("tree_sha256")
    if not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
        return False
    if kind == "path":
        path = repo.get("path")
        return isinstance(path, str) and bool(path) and "\0" not in path
    return kind == "real" and all(isinstance(repo.get(key), str)
                                  and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", repo[key])
                                  for key in ("name", "version"))


@dataclass(frozen=True)
class Suite:
    id: str
    title: str
    description: str
    path: Path
    task_count: int
    languages: tuple[str, ...]
    default_groups: tuple[str, ...]
    default_windows: tuple[int, int]
    estimated_calls: dict[str, int]
    requirements: tuple[str, ...]

    def availability(self) -> str:
        """An empty reason denotes availability. Skip content hashing and trial runs."""
        if not self.path.is_file():
            return "找不到题目文件。请恢复评测集文件。"
        for requirement in self.requirements:
            if requirement == "jdk" and not (shutil.which("java") and shutil.which("javac")):
                return "缺少 Java 开发工具。请安装 JDK，并让系统能找到 java 和 javac。"
            if requirement == "docutils":
                source = Path(os.environ.get("ASES_REAL_SRC", "runs/real-src")) / "docutils-0.21.2"
                if not (source / "docutils/__init__.py").is_file() or not (source / "test/alltests.py").is_file():
                    return "缺少 docutils 0.21.2 源码。请解包到 runs/real-src，或设置 ASES_REAL_SRC。"
            if requirement not in {"none", "jdk", "docutils"}:
                return "当前服务还不支持这套评测集所需的准备步骤。"
        return ""


class SuiteRegistry:
    def __init__(self, root: Path | None = None, *, private_paths: tuple[Path, ...] = ()) -> None:
        root = (root or config.REPO_ROOT).resolve()
        self.data = (root / "bench/data").resolve()
        extra = os.environ.get("ASES_SUITES_DIR")
        self.extra = Path(extra).expanduser().resolve() if extra else None
        self.private = frozenset(private_paths)
        self.builtins: dict[str, Suite] = {}
        for row in json.loads((root / "bench/suites.json").read_text(encoding="utf-8")):
            relative = Path(row["path"])
            if relative.is_absolute() or not all(map(_public_part, relative.parts)):
                raise ValueError("评测集清单包含不可用的路径。")
            suite = Suite(**{**row, "path": self.data / relative,
                             **{key: tuple(row[key]) for key in
                                ("languages", "default_groups", "default_windows", "requirements")}})
            self.builtins[suite.id] = suite

    def _roots(self) -> Iterator[tuple[str, Path]]:
        yield "bench/data/", self.data
        if self.extra is not None and self.extra != self.data:
            yield "local/", self.extra

    def _custom(self, key: str, path: Path) -> Suite:
        return Suite(key, path.stem, "来自本机题目文件。", path, 0, (), DEFAULT_GROUPS,
                     (100_000, 200_000), ESTIMATED_CALLS, ("none",))

    def list(self) -> Iterator[Suite]:
        yield from self.builtins.values()
        known = {suite.path for suite in self.builtins.values()}
        for prefix, base in self._roots():
            for folder, dirs, files in base.walk():
                dirs[:] = sorted(name for name in dirs if _public_part(name))
                for name in sorted(files):
                    path = folder / name
                    if path not in known and _allowed_file(path, base, self.private):
                        known.add(path)
                        yield self._custom(prefix + path.relative_to(base).as_posix(), path)

    def get(self, key: str) -> Suite:
        if key in self.builtins:
            return self.builtins[key]
        key = key.removeprefix("./")
        for prefix, base in self._roots():
            if key.startswith(prefix):
                path = base / key.removeprefix(prefix)
            elif Path(key).is_absolute() or prefix == "local/":
                path = base / key
            else:
                continue
            if _allowed_file(path, base, self.private):
                return self._custom(prefix + path.relative_to(base).as_posix(), path)
        raise ValueError("找不到这套评测集。请选择清单里的评测集或允许目录下的题目文件。")

    def tasks(self, suite: Suite) -> list[Task]:
        if reason := suite.availability():
            raise ValueError(reason)
        if not any(_allowed_file(suite.path, base, self.private) for _, base in self._roots()):
            raise ValueError("评测集文件必须放在允许的目录中，且不能使用链接。")
        return checked_tasks(suite.path)

    def options(self) -> list[dict]:
        choices = []
        for suite in self.list():
            counts = {}
            reason = suite.availability()
            if not reason:
                try:
                    tasks = self.tasks(suite)
                    for name, selected in (("3", tasks[:3]), ("10", tasks[:10]), ("all", tasks)):
                        counts[name] = {group: sum(eligible(task, group) for task in selected)
                                        for group in ESTIMATED_CALLS}
                    suite = replace(suite, task_count=len(tasks))
                except ValueError as exc:
                    reason = str(exc)
            public = asdict(suite)
            del public["path"]
            choices.append({**public, "available": not reason, "reason": reason, "counts": counts})
        return choices


def register(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser("suites", help="列出可用的评测集")
    parser.set_defaults(handler=_list)


def _list(_args: argparse.Namespace) -> None:
    for suite in SuiteRegistry().options():
        state = "可运行" if suite["available"] else suite["reason"]
        print(f'{suite["id"]}\t{suite["title"]}\t{suite["task_count"]} 题\t{suite["description"]}\t{state}')
