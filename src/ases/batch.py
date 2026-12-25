"""Run and resume named benchmark suites from the portal's job queue."""

from __future__ import annotations

import hashlib
import json
import logging
import math
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field, replace
from functools import lru_cache
from pathlib import Path
from threading import Event, RLock, Thread
from time import time
from typing import BinaryIO, Literal, get_args

from ases import config
from ases.agents.isolation import ISOLATIONS, Isolation, resolve_isolation
from ases.agents.kernels import KERNEL_CHOICES, Kernel, KernelSelection
from ases.agents.pi import AgentResult, PiConfig
from ases.agents.rlm import LocalRepl, configured_runner
from ases.batch_progress import BatchLedger, BatchProgress, markdown, records
from ases.bench.cli_run import _dirty
from ases.bench.report import group_window, write_markdown
from ases.bench.runners import GROUPS, RunContext, _run_id, run_many, validate_techniques
from ases.bench.schema import RunResult, Task, TaskType, read_tasks, write_jsonl
from ases.bench.suites import Suite, eligible
from ases.compare import CompareRuntime
from ases.compare.engine import _json, _write
from ases.core.techniques import Techniques
from ases.gateway.client import ProxyClient
from ases.gateway.proxy import make_server
from ases.models import ModelProfile
from ases.platform import lock_file, run_git

ACTIVE = frozenset({"queued", "running", "cancelling"})
RESUMABLE = frozenset({"interrupted", "cancelled", "failed"})
SelectionMode = Literal["all", "first", "types", "ids"]
_LOG = logging.getLogger(__name__)
_TECHNIQUE_MESSAGES = {
    "consult=on requires protocol=v2": "打开「互相提问」需要选择「共享白板」。",
    "global_view=query requires index=knowledge": "按问题导航需要选择「代码和文档一起」。",
    "global_view=on requires index=knowledge": "打开「先看全貌」需要选择「代码和文档一起」。",
    "consult=on requires helper agents (group C)": "打开「互相提问」时，请取消选择「ASES 去掉区域专家」。",
    "sweep=on requires a QA task with helper agents (group C)":
        "「逐块通读」只适用于有区域专家的问答题。请选择问答题，并取消选择「ASES 去掉区域专家」。",
}


def _technique_message(error: ValueError) -> str:
    return _TECHNIQUE_MESSAGES.get(str(error), "请为每项做法选择清单中的设置。")


def _words(value: object) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)) or any(not isinstance(word, str) or not word for word in value):
        raise ValueError("请选择清单中的有效选项。")
    return tuple(dict.fromkeys(value))


@dataclass(frozen=True)
class TaskSelection:
    mode: SelectionMode = "first"
    limit: int | None = 3
    types: tuple[str, ...] = ()
    ids: tuple[str, ...] = ()

    @classmethod
    def parse(cls, value: object) -> TaskSelection:
        if not isinstance(value, dict) or set(value) - cls.__dataclass_fields__.keys():
            raise ValueError("请选择全部、前几道题、题型或题号。")
        mode = value.get("mode")
        if mode not in get_args(SelectionMode):
            raise ValueError("请选择全部、前几道题、题型或题号。")
        limit = value.get("limit")
        types = _words(value.get("types", ()))
        ids = _words(value.get("ids", ()))
        if (mode == "first" and (type(limit) is not int or limit < 1)
                or mode != "first" and limit is not None
                or mode == "types" and (not types or set(types).difference(get_args(TaskType)))
                or mode != "types" and types or mode == "ids" and not ids or mode != "ids" and ids):
            raise ValueError("跑题数量、题型或题号无效。")
        return cls(mode, limit, types, ids)

    def select(self, tasks: list[Task]) -> list[Task]:
        if self.mode == "first":
            return tasks[:self.limit]
        if self.mode == "types":
            if set(self.types).difference(task.type for task in tasks):
                raise ValueError("这套评测集中没有所选题型。")
            return [task for task in tasks if task.type in self.types]
        if self.mode == "ids":
            if set(self.ids).difference(task.id for task in tasks):
                raise ValueError("这套评测集中找不到所选题号。")
            return [task for task in tasks if task.id in self.ids]
        return tasks


@dataclass(frozen=True)
class BatchSpec:
    suite: str
    model_profile: str
    kernel: str = "auto"
    isolation: str = "auto"
    selection: TaskSelection = field(default_factory=TaskSelection)
    groups: tuple[str, ...] = ("C", "B")
    small_window: int = 100_000
    big_window: int = 200_000
    reps: int = 1
    concurrency: int = 2
    budget_usd: float | None = None
    techniques: Techniques = Techniques()
    model_config: str | None = None

    @classmethod
    def parse(cls, fields: Mapping) -> BatchSpec:
        if set(fields) - cls.__dataclass_fields__.keys():
            raise ValueError("批量任务包含未知设置。模型地址和密钥请在本机配置。")
        value = dict(fields)
        for key in ("suite", "model_profile"):
            if not isinstance(value.get(key), str) or not value[key].strip() or "\0" in value[key]:
                raise ValueError("请选择评测集和模型。")
        if value.get("model_config") is not None and not isinstance(value["model_config"], str):
            raise ValueError("请选择门户列出的模型配置文件。")
        if "selection" in value:
            value["selection"] = TaskSelection.parse(value["selection"])
        if "groups" in value:
            value["groups"] = _words(value["groups"])
        try:
            value["techniques"] = Techniques.parse(value.get("techniques", {}))
        except ValueError as exc:
            raise ValueError(_technique_message(exc)) from None
        spec = cls(**value)
        if "C" not in spec.groups or set(spec.groups).difference(GROUPS):
            raise ValueError("对照组必须包含 ASES。请从清单中选择对照组。")
        if spec.kernel not in KERNEL_CHOICES or spec.isolation not in ISOLATIONS:
            raise ValueError("请选择可用的内核和隔离方式。")
        if any(type(n) is not int or n < 1 for n in (spec.small_window, spec.big_window, spec.reps, spec.concurrency)):
            raise ValueError("窗口、重复次数和同时运行数必须是正整数。")
        if spec.small_window > spec.big_window:
            raise ValueError("小窗口不能大于大窗口。")
        return spec

    def validate(self, profile: ModelProfile, tasks: list[Task], *, max_usd: float, confirmed: bool) -> None:
        if not tasks:
            raise ValueError("没有选中的题目。")
        if any(not any(eligible(task, group) for task in tasks) for group in self.groups):
            raise ValueError("有对照组只做问答，所选题目里没有问答题。")
        try:
            validate_techniques(self.techniques, self.groups, tasks)
        except ValueError as exc:
            raise ValueError(_technique_message(exc)) from None
        if self.big_window > profile.context_window:
            raise ValueError(f"大窗口设为 {self.big_window:,} token，所选模型上限为 {profile.context_window:,} token。"
                             "请调小大窗口或换一个模型。")
        if profile.has_price:
            budget = self.budget_usd
            if type(budget) not in (int, float) or not 0 <= budget <= max_usd:
                raise ValueError(f"费用上限必须在 0 到 {max_usd:g} 美元之间。")
            if not confirmed:
                raise ValueError("请确认费用上限后再开始。")

    def window(self, group: str) -> int:
        return group_window(group, self.small_window, self.big_window)


def _artifact(path: Path) -> Path:
    if path.is_symlink() or not path.is_file():
        raise FileNotFoundError("找不到批量任务记录。")
    return path


def _read(path: Path) -> dict:
    return json.loads(_artifact(path).read_text(encoding="utf-8"))


def batch_state(path: Path) -> dict:
    state = _read(path / "job.json")
    spec = state["spec"]
    if isinstance(flags := spec.get("techniques"), list):
        # Jobs created with checkboxes had two explicit choices and per-task defaults.
        spec["techniques"] = asdict(Techniques(
            index="knowledge" if "knowledge" in flags else "auto",
            protocol="v2" if "shared-board" in flags else "auto",
        ))
    return state


def _lease(path: Path) -> BinaryIO:
    lock_path = path / ".exp.lock"
    if lock_path.is_symlink():
        raise ValueError("批量任务目录不可用。")
    file = lock_path.open("a+b")
    try:
        lock_file(file, blocking=False)
    except BaseException:
        file.close()
        raise
    return file


def interrupt_batch(path: Path) -> None:
    """Mark a job interrupted if its former worker no longer holds the experiment lock."""
    try:
        with _lease(path):
            state = batch_state(path)
            if state["status"] in ACTIVE:
                state.update(status="interrupted", finished_at=time(), error="服务已重启，可以继续跑剩余题目。")
                _write(path / "job.json", _json(state))
    except BlockingIOError:
        pass


def _progress(spec: BatchSpec, tasks: list[Task], *, free: bool) -> BatchProgress:
    return BatchProgress(tasks, spec.groups, small_window=spec.small_window, big_window=spec.big_window,
                         reps=spec.reps, concurrency=spec.concurrency, free=free)


def _results(progress: BatchProgress, path: Path) -> None:
    for record in records(path / "results.jsonl"):
        row = RunResult(**record)
        if row.task_id in progress.types and row.group in progress.groups:
            progress.finish(row)


@lru_cache(maxsize=8)
def _saved_progress(path: Path, _stamp: tuple) -> BatchProgress:
    state = batch_state(path)
    spec = BatchSpec.parse(state["spec"])
    progress = _progress(spec, read_tasks(_artifact(path / "tasks.jsonl")), free=state["free"])
    _results(progress, path)
    for entry in records(path / "ledger.jsonl"):
        progress.call(entry)
    return progress


def saved_progress(path: Path) -> BatchProgress:
    stats = ((path / name).stat() for name in ("job.json", "results.jsonl", "ledger.jsonl"))
    stamp = tuple((stat.st_mtime_ns, stat.st_size) for stat in stats)
    return _saved_progress(path, stamp)


class _FactoryKernel:
    """Adapt the comparison runtime's injectable factory to the benchmark runner."""

    def __init__(self, runtime: CompareRuntime, port: int, directory: Path, cancelled: Event) -> None:
        self.runtime, self.port, self.directory, self.cancelled = runtime, port, directory, cancelled

    def run(self, workdir: Path, prompt: str, cfg: PiConfig, *, run_id: str) -> AgentResult:
        factory = self.runtime.pi_factory
        assert factory is not None
        kernel = factory(run_id.partition("-")[0], self.port, self.directory, self.cancelled)
        if kernel is None:
            raise OSError("Coding kernel unavailable")
        return kernel.run(workdir, prompt, cfg, run_id=run_id)


class BatchJob:
    def __init__(self, path: Path, runtime: CompareRuntime, kernel: KernelSelection, isolation: Isolation,
                 lease: BinaryIO, glossary: dict, state: dict, spec: BatchSpec, tasks: list[Task], *,
                 retry: bool = False) -> None:
        self.path, self.id, self.state, self.spec = path, state["id"], state, spec
        self.runtime, self.kernel, self.isolation, self.tasks = runtime, kernel, isolation, tasks
        self.lease, self.glossary, self.retry = lease, glossary, retry
        self.redact = runtime.redactor(job_dir=path)
        self.lock, self.cancelled, self.exhausted = RLock(), Event(), Event()
        self.progress = _progress(spec, tasks, free=state["free"])
        _results(self.progress, path)
        self.windows = {_run_id(group, task, rep): spec.window(group) for task in tasks for group in spec.groups
                        if eligible(task, group) for rep in range(spec.reps)}
        self.ledger = BatchLedger(path / "ledger.jsonl", self.windows, self.progress)

    @classmethod
    def create(cls, path: Path, suite: Suite, spec: BatchSpec, tasks: list[Task], runtime: CompareRuntime,
               kernel: KernelSelection, isolation: Isolation, glossary: dict) -> BatchJob:
        try:
            revision = run_git("rev-parse", "HEAD", cwd=config.REPO_ROOT,
                               capture_output=True, encoding="utf-8", errors="replace").stdout.strip()
        except OSError:
            raise ValueError("无法运行 Git 来记录评测版本。请确认已安装 Git，且门户进程的 PATH 能找到它。") from None
        path.mkdir(mode=0o700)
        lease = _lease(path)
        try:
            write_jsonl(path / "tasks.jsonl", tasks)
            for name in ("results.jsonl", "ledger.jsonl"):
                (path / name).touch(mode=0o600)
            profile = runtime.profile
            state = {
                "id": path.name, "kind": "batch", "title": suite.title, "status": "queued", "error": "",
                "created_at": time(), "started_at": None, "finished_at": None, "spec": asdict(spec),
                "kernel": kernel.name, "kernel_version": kernel.version, "isolation": isolation.mode,
                "free": not profile.has_price, "pricing_unknown": profile.pricing_unknown, "task_count": len(tasks),
                "estimated_calls": spec.reps * sum(suite.estimated_calls[group] for task in tasks
                                                   for group in spec.groups if eligible(task, group)),
            }
            task_hash = hashlib.sha256((path / "tasks.jsonl").read_bytes()).hexdigest()
            _write(path / "exp.json", _json({
                "tasks": "tasks.jsonl", "tasks_sha256": task_hash, "suite": spec.suite,
                "groups": ",".join(spec.groups), "small_window": spec.small_window, "big_window": spec.big_window,
                "reps": spec.reps, "concurrency": spec.concurrency, "budget": spec.budget_usd,
                "git_commit": revision, "model_profile": profile.name, "context_window": profile.context_window,
                "model": profile.model, "kernel": kernel.name, "kernel_version": kernel.version,
                "isolation": isolation.mode, "pi_image": kernel.image_id,
                "techniques": spec.techniques.to_dict(),
            }))
            job = cls(path, runtime, kernel, isolation, lease, glossary, state, spec, tasks)
            job._save()
            return job
        except BaseException:
            lease.close()
            raise

    @classmethod
    def reopen(cls, path: Path, runtime: CompareRuntime, kernel: KernelSelection, glossary: dict, *,
               retry: bool) -> BatchJob:
        try:
            lease = _lease(path)
        except BlockingIOError:
            raise ValueError("这项任务仍在运行或排队。") from None
        try:
            state = batch_state(path)
            if state["status"] in ACTIVE or not retry and state["status"] not in RESUMABLE:
                raise ValueError("这项任务当前不能继续运行。")
            spec = BatchSpec.parse(state["spec"])
            exp = _read(path / "exp.json")
            profile = runtime.profile
            if (profile.model, profile.context_window, not profile.has_price) != (
                    exp["model"], exp["context_window"], state["free"]):
                raise ValueError("模型设置已变更。请恢复原设置，或开始新的批量任务。")
            if (state["kernel"], state["kernel_version"], exp.get("pi_image")) != (
                    kernel.name, kernel.version, kernel.image_id):
                raise ValueError("内核或版本已变更。请使用原来的内核版本，或开始新的批量任务。")
            task_file = _artifact(path / "tasks.jsonl")
            if hashlib.sha256(task_file.read_bytes()).hexdigest() != exp["tasks_sha256"]:
                raise ValueError("已保存的题目文件有变更，无法继续这项任务。")
            isolation = resolve_isolation(state["isolation"], warn=False) if kernel.local else Isolation()
            job = cls(path, runtime, kernel, isolation, lease, glossary, state, spec, read_tasks(task_file),
                      retry=retry)
            if retry and not job.progress.infra_ids():
                raise ValueError("没有运行服务故障可重试。")
            state.update(status="queued", finished_at=None, error="")
            job._save()
            return job
        except BaseException:
            lease.close()
            raise

    def _save(self) -> None:
        _write(self.path / "job.json", _json(self.state))

    def snapshot(self) -> dict:
        with self.lock:
            return status_view(self.state, self.progress)

    def cancel(self) -> str:
        with self.lock:
            if self.state["status"] in ACTIVE:
                self.cancelled.set()
                if self.state["status"] == "queued":
                    self.state.update(status="cancelled", finished_at=time())
                    self._write_report(partial=True)
                    self._save()
                    self.close()
                else:
                    self.state["status"] = "cancelling"
                    self._save()
            return self.state["status"]

    def close(self) -> None:
        self.lease.close()

    def run(self) -> None:
        with self.lock:
            if self.cancelled.is_set():
                return
            self.state.update(status="running", started_at=time())
            self._save()
        status, error = "completed", ""
        try:
            has_work = self.retry or len(self.progress.rows) < len(self.windows)
            if has_work and self.runtime.profile.needs_key and not self.runtime.api_key:
                status, error = "failed", "模型还未配置所需的密钥。请在本机配置后继续。"
            elif has_work:
                self._run()
                if self.exhausted.is_set():
                    status, error = "budget_exhausted", "已达到费用上限。"
                elif len(self.progress.rows) < len(self.windows):
                    status = "interrupted"
        except Exception as exc:
            _LOG.warning("Batch %s: %s", self.id, self.redact.text(str(exc)))
            status, error = "failed", "批量任务未能运行。请检查内核、模型和运行目录后继续。"
        self.progress.report()
        with self.lock:
            if self.cancelled.is_set():
                status, error = "cancelled", ""
            self.progress.stop()
            self._write_report(partial=status != "completed")
            self.state.update(status=status, error=error, finished_at=time())
            self._save()

    def _write_report(self, *, partial: bool) -> None:
        write_markdown(self.path / "report.md", self.redact.text(markdown(
            self.state["title"], self.progress.report(), self.glossary, partial=partial)))

    def _run(self) -> None:
        spec, profile = self.spec, self.runtime.profile
        ledger = self.ledger
        budget = spec.budget_usd if profile.has_price else math.inf
        assert budget is not None
        if profile.has_price and ledger.total_cost() >= budget:
            self.exhausted.set()
            return
        with make_server(0, self.runtime.api_key, ledger, budget, upstream_base_url=self.runtime.upstream_base_url,
                         job_windows=self.windows, cancelled=self.cancelled, on_call=self._on_call,
                         profile=profile) as server:
            thread = Thread(target=server.serve_forever, kwargs={"poll_interval": .01}, daemon=True)
            thread.start()
            try:
                ctx = self._context(ledger, server.server_port)
                run_many(list(spec.groups), self.tasks, ctx, reps=spec.reps, concurrency=spec.concurrency,
                         budget_usd=budget, results_path=self.path / "results.jsonl", retry_infra=self.retry,
                         run_ids=self.progress.infra_ids() if self.retry else None, stop_scheduling=self.exhausted,
                         on_start=self.progress.start, on_result=self.progress.finish)
            finally:
                server.shutdown()
                thread.join()
        if profile.has_price and ledger.total_cost() >= budget:
            self.exhausted.set()

    def _on_call(self, entry: dict) -> None:
        if entry.get("budget_scope") == "job":
            self.exhausted.set()

    def _context(self, ledger: Ledger, port: int) -> RunContext:
        spec, profile = self.spec, self.runtime.profile
        work_isolation = self.isolation if self.kernel.local else None
        pi: Kernel
        if self.runtime.pi_factory is not None:
            pi = _FactoryKernel(self.runtime, port, self.path / "pi", self.cancelled)
        else:
            pi = self.kernel.create(port, self.path / "pi", profile=profile, redact=self.redact,
                                    cancelled=self.cancelled, isolation=self.isolation)
        rlm = self.runtime.rlm
        if "R" in spec.groups:
            if rlm is None:
                rlm = configured_runner(local=self.kernel.local or self.runtime.rlm_local,
                                        batch=self.runtime.rlm_batch, isolation=self.isolation)
            elif self.kernel.local:
                rlm = replace(rlm, repl=LocalRepl(self.isolation))
        revision = run_git("rev-parse", "HEAD", cwd=config.REPO_ROOT,
                           capture_output=True, encoding="utf-8", errors="replace").stdout.strip()
        return RunContext(
            self.path, ledger, ProxyClient(port=port, model=profile.model, timeout_s=profile.client_timeout_s),
            pi, small_window=spec.small_window, big_window=spec.big_window, port=port,
            git_commit=revision + ("+dirty" if _dirty() else ""), rlm=rlm, cancelled=self.cancelled,
            record_handoffs=True, techniques=spec.techniques, profile=profile,
            redact=self.redact, kernel=self.kernel, isolation=work_isolation,
            omit_paths=self.runtime.private_paths(),
            test_isolation=self.isolation if self.runtime.sandbox_tests else None,
        )


def status_view(state: dict, progress: BatchProgress) -> dict:
    status = state["status"]
    view = dict(state)
    if state["free"]:
        view["spec"] = {key: value for key, value in state["spec"].items() if key != "budget_usd"}
    base = f'/api/batches/{state["id"]}'
    summary = progress.snapshot(active=status == "running")
    return {**view, **summary, "can_resume": status in RESUMABLE,
            "can_retry": status not in ACTIVE and any(group["infra_errors"] for group in summary["groups"].values()),
            "report": base + "/report", "report_md": base + "/report.md", "export": base + "/export"}
