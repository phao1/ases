"""Run independent repository comparisons through one job-scoped gateway."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from threading import Event, RLock, Thread
from uuid import uuid4

from ases import config, tokens
from ases.agents.isolation import Isolation, resolve_isolation, work_root
from ases.agents.kernels import Kernel, KernelUnavailable, kernel_choice, resolve_kernel
from ases.agents.opencode import LocalOpenCodeRunner
from ases.agents.pi import LocalPiRunner, PiRunner
from ases.agents.rlm import LocalRepl, RLMRunner, configured_runner
from ases.bench.runners import RunContext, infra_error, run_agent, run_techniques, task_prompt, user_b0_output
from ases.bench.schema import RunResult, Task
from ases.bench.suites import ESTIMATED_CALLS
from ases.bench.synth.tasks import prepare_workdir
from ases.core.handoff import HandoffRecorder
from ases.core.tools import TestRun
from ases.gateway.client import BudgetExhausted, ProxyClient
from ases.gateway.proxy import make_server
from ases.ledger import Ledger, summarize
from ases.model_options import read_key
from ases.models import ModelProfile, builtin_profile, parse_base_url, select_profile
from ases.privacy import SecretRedactor

from .artifacts import DIFF_LIMIT, changes, run_test
from .privacy import Redactor
from .report import comparison_report, markdown
from .source import RepoSource
from .spec import CompareSpec

TERMINAL_STATES = {"completed", "failed", "cancelled", "budget_exhausted"}
PiFactory = Callable[[str, int, Path, Event], Kernel | None]


@dataclass(frozen=True)
class CompareRuntime:
    api_key: str | None = field(default=None, repr=False)
    upstream_base_url: str | None = field(default=None, repr=False)
    pi_factory: PiFactory | None = None
    rlm: RLMRunner | None = None
    profile: ModelProfile = field(default_factory=builtin_profile)
    env_file: Path | None = field(default=None, repr=False)
    kernel: str | None = None
    isolation: str | None = None
    sandbox_tests: bool = False
    rlm_local: bool = False
    rlm_batch: bool = False
    extra_private_paths: tuple[Path, ...] = field(default=(), repr=False)

    def __post_init__(self) -> None:
        if self.upstream_base_url is not None:
            parse_base_url(self.upstream_base_url)
        if self.api_key is None and not self.profile.builtin:
            object.__setattr__(self, "api_key", self.profile.read_key())

    @classmethod
    def from_env(cls, profile: ModelProfile | None = None, *, env_file: Path | None = None) -> CompareRuntime:
        profile = select_profile() if profile is None else profile
        return cls(read_key(profile, env_file), profile=profile, env_file=env_file)

    @property
    def endpoint(self) -> str:
        return self.upstream_base_url or self.profile.base_url

    def redactor(self, *, job_dir: Path | None = None, source: Path | None = None) -> Redactor:
        return Redactor(self.api_key, base_url=self.endpoint, header_values=self.profile.headers().values(),
                        job_dir=job_dir, source=source)

    def private_paths(self) -> tuple[Path, ...]:
        paths = (*self.profile.private_paths(), *self.extra_private_paths)
        if self.env_file is not None and self.profile.builtin and self.profile.api_key_env == "DEEPSEEK_API_KEY":
            paths = (*paths, self.env_file.absolute(), self.env_file.resolve())
        return paths


def _task(spec: CompareSpec, task_id: str, *, repo: dict | None = None, size: int = 0) -> Task:
    qa = spec.mode == "qa"
    return Task(task_id, "U2" if qa else "U1", 0, size, spec.prompt,
                tools_mode="readonly" if qa else "full", meta={"answer_format": spec.answer_format}, repo=repo)


def _check_windows(spec: CompareSpec, profile: ModelProfile) -> None:
    for group in spec.groups:
        profile.check_window(group, spec.window(group))


def estimate(spec: CompareSpec, profile: ModelProfile | None = None, *,
             omit: tuple[Path, ...] = ()) -> dict:
    """Estimate input size and rough group costs using repository text and configured prices."""
    profile = select_profile(name=spec.model_profile) if profile is None else profile
    _check_windows(spec, profile)
    source = RepoSource.parse(spec.repo, spec.ref)
    prompt = task_prompt(_task(spec, "estimate"))
    scan = source.scan(prompt, omit=(*omit, *profile.private_paths()))
    peak = profile.peak_pricing and config.is_peak()
    groups = []
    for group in spec.groups:
        window = spec.window(group)
        calls = ESTIMATED_CALLS[group]
        output = user_b0_output(window) if group == "B0" else min(1500, window // 5)
        output = profile.output_limit(output, window)
        input_tokens = scan.prompt_tokens if group == "B0" else min(window - output, scan.repo_tokens + tokens.estimate(prompt) + 1024)
        cost = profile.cost_usd(0, calls * input_tokens, calls * output, peak=peak)
        groups.append({"group": group, "window": window, "estimated_calls": calls, "estimated_usd": cost,
                       "estimated_input_tokens": input_tokens,
                       "fits": input_tokens + output <= window if group == "B0" else None})
    return {"repo_tokens": scan.repo_tokens, "model": profile.model, "model_profile": profile.name,
            "free": not profile.has_price, "pricing_unknown": profile.pricing_unknown,
            "context_window": profile.context_window, "peak": peak, "groups": groups,
            "estimated_usd": sum(group["estimated_usd"] for group in groups), "budget_usd": spec.budget_usd}


def _json(value: dict) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False) + "\n"


def _write(path: Path, text: str) -> None:
    staged = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as temp:
            staged = Path(temp.name)
            temp.write(text)
        # Windows can deny replacing a file whose writing handle is still open.
        os.replace(staged, path)
    finally:
        if staged is not None:
            staged.unlink(missing_ok=True)


class ComparisonJob:
    def __init__(self, spec: CompareSpec, job_dir: Path | None = None, *,
                 runtime: CompareRuntime | None = None, job_id: str | None = None,
                 omit: tuple[Path, ...] = ()) -> None:
        if not spec.prompt.strip():
            raise ValueError("A task prompt is required")
        self.spec = spec
        self.runtime = CompareRuntime.from_env(select_profile(name=spec.model_profile)) if runtime is None else runtime
        profile = self.runtime.profile
        _check_windows(spec, profile)
        self.source = RepoSource.parse(spec.repo, spec.ref)
        self.id = job_id or uuid4().hex
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", self.id):
            raise ValueError("Invalid comparison job identifier")
        self.path = (job_dir or config.RUNS_DIR / "compare" / self.id).resolve()
        if self.source.local == self.path:
            raise ValueError("The job directory must be distinct from the repository")
        if self.source.local and any(self.source.local.is_relative_to(folder) for folder in omit):
            raise ValueError("The source repository must be outside the portal jobs directory")
        requested = kernel_choice(spec.kernel if spec.kernel is not None else self.runtime.kernel)
        self.kernel = None
        self.kernel_error = "infra: Install Pi or OpenCode with scripts/setup_source.sh."
        if self.runtime.pi_factory is None:
            try:
                self.kernel = resolve_kernel(requested)
            except KernelUnavailable as exc:
                if requested is not None:
                    raise
                self.kernel_error = f"infra: {exc}"
        local = self.kernel is not None and self.kernel.local
        sandbox_tests = spec.sandbox_tests or self.runtime.sandbox_tests
        isolation = None
        if local or sandbox_tests or self.runtime.rlm_local:
            isolation = resolve_isolation(spec.isolation if spec.isolation is not None else self.runtime.isolation)
        self.isolation = isolation if local else None
        self.test_isolation = isolation if sandbox_tests else None
        self.path.mkdir(parents=True, exist_ok=True, mode=0o700)
        if any(self.path.iterdir()):
            raise ValueError("Use an empty job directory")
        self.work = work_root(self.path) if local else self.path / "work"
        self.omit = (self.path, self.work, *omit, *self.runtime.private_paths())
        self.rlm = self.runtime.rlm
        if "R" in spec.groups:
            if self.rlm is None:
                self.rlm = configured_runner(local=local or self.runtime.rlm_local, batch=self.runtime.rlm_batch,
                                             isolation=isolation)
            elif local:
                self.rlm = replace(self.rlm, repl=LocalRepl(isolation))
        self.redact = self.runtime.redactor(job_dir=self.path, source=self.source.local)
        self.pristine = self.path / "pristine"
        self.ledger = Ledger(self.path / "ledger.jsonl")
        self.cancelled, self.exhausted = Event(), Event()
        self.lock = RLock()
        self.rows: dict[str, RunResult] = {}
        self.active_trace: dict[str, list[dict]] = {group: [] for group in spec.groups}
        self.kernel_meta = {"kernel": self.kernel.name if self.kernel else None,
                            "kernel_version": self.kernel.version if self.kernel else None}
        if isolation is not None:
            self.kernel_meta["isolation"] = isolation.mode
        fields = {**asdict(spec), **self.kernel_meta, "sandbox_tests": sandbox_tests,
                  "techniques": spec.techniques.to_dict(), "model_profile": profile.name,
                  "free": not profile.has_price, "pricing_unknown": profile.pricing_unknown}
        if spec.protocol == "v1":
            del fields["protocol"]
        self.state = {
            "id": self.id, "status": "queued", "created_at": time.time(), "started_at": None, "finished_at": None,
            "spec": self.redact.json({**fields, "repo": "pristine", "source": self.source.label,
                                      "model": profile.model, "model_profile": profile.name,
                                      "context_window": profile.context_window}),
            "groups": {group: {"status": "queued", "window": spec.window(group),
                               "run_id": f"{group}-{self.id}-r0", "started_at": None, "finished_at": None}
                       for group in spec.groups},
        }
        for name in ("ledger.jsonl", "events.jsonl", "results.jsonl", "job.json"):
            (self.path / name).touch(exist_ok=False, mode=0o600)
        self._save()

    def _save(self) -> None:
        _write(self.path / "job.json", _json(self.state))

    def _append(self, name: str, data: dict) -> None:
        with (self.path / name).open("a", encoding="utf-8") as stream:
            stream.write(_json(data))

    def _event(self, group: str, event_type: str, **details: object) -> None:
        self._append("events.jsonl", self.redact.json({"ts": time.time(), "group": group, "type": event_type, **details}))

    def _activity(self, group: str, event: dict) -> None:
        if self.cancelled.is_set():
            raise _Cancelled
        action = self.redact.text(event["kind"])
        detail = self.redact.text(event["detail"])
        with self.lock:
            self.active_trace[group].append({"action": action, "detail": detail})
            self._event(group, "activity", kind=action, detail=detail)

    def _call(self, entry: dict) -> None:
        if entry.get("budget_scope") == "job":
            self.exhausted.set()
        with self.lock:
            self._event(entry["run_id"].split("-", 1)[0], "call", **entry)

    def cancel(self) -> str:
        with self.lock:
            status = self.state["status"]
            if status not in TERMINAL_STATES:
                self.cancelled.set()
                if status == "queued":
                    self._finish("cancelled", "Cancelled before starting")
                else:
                    self.state["status"] = "cancelling"
                    self._save()
            return self.state["status"]

    def _budget_spent(self) -> bool:
        return self.exhausted.is_set() or self.runtime.profile.has_price and self.ledger.total_cost() >= self.spec.budget_usd

    def _new_row(self, group: str) -> RunResult:
        info = self.state["groups"][group]
        return RunResult(self.id, group, info["run_id"], None, meta={
            "window": info["window"], "protocol": self.spec.protocol, **self.kernel_meta,
            "techniques": run_techniques(self.spec.techniques, group, _task(self.spec, self.id)).to_dict(),
            "files_changed": [], "diff_stat": "", "diff": "", "diff_truncated": False,
            "call_series": [], "max_delivered_tokens": 0, "unmetered_calls": 0,
        })

    def _pi(self, group: str, port: int) -> Kernel | None:
        if group not in {"A", "B"} and (group != "C" or self.spec.mode != "edit"):
            return None
        state_dir = self.path / "pi"
        if self.runtime.pi_factory is not None:
            pi = self.runtime.pi_factory(group, port, state_dir, self.cancelled)
            if pi is None and group in {"A", "B"}:
                raise _KernelUnavailable(self.kernel_error)
            return pi
        if self.kernel is None:
            if group in {"A", "B"}:
                raise _KernelUnavailable(self.kernel_error)
            return None
        profile = self.runtime.profile
        redact = SecretRedactor(self.runtime.api_key, base_url=self.runtime.endpoint,
                                header_values=profile.headers().values())
        return self.kernel.create(port, state_dir, cancelled=self.cancelled, profile=profile, redact=redact,
                                  isolation=self.isolation or Isolation())

    def _check(self, workdir: Path) -> TestRun:
        result = run_test(self.spec.test_command, workdir, self.cancelled, isolation=self.test_isolation)
        if self.cancelled.is_set():
            raise _Cancelled
        output = self.redact.text(result.output)
        status = "Test command timed out." if result.timed_out else f"Test command exit code: {result.exit_code}."
        return TestRun(result.exit_code == 0, f"{output}\n{status}", output)

    def _grade(self, workdir: Path) -> dict:
        result = run_test(self.spec.test_command, workdir, self.cancelled, isolation=self.test_isolation)
        return self.redact.json({**asdict(result), "success": result.exit_code == 0})

    def _group(self, group: str, task: Task, port: int) -> tuple[RunResult, str]:
        row = self._new_row(group)
        with self.lock:
            if self.cancelled.is_set():
                row.error = "Cancelled before starting"
                return row, "cancelled"
            state = self.state["groups"][group]
            state.update(status="running", started_at=time.time())
            self.ledger.set_attempt_start(row.run_id, state["started_at"])
            self._event(group, "started", run_id=row.run_id, window=state["window"])
            self._save()
        started = time.monotonic()
        workdir = None
        recorder = (HandoffRecorder(self.path / "handoffs" / f"{row.run_id}.jsonl", row.run_id,
                                    redact=self.redact.text) if group in {"C", "C1"} else None)
        pi = None
        try:
            pi = self._pi(group, port)
            root = self.work
            if self.isolation is None and isinstance(pi, (LocalPiRunner, LocalOpenCodeRunner)):
                root = work_root(self.path)
            workdir = root / row.run_id / self.source.package_name
            prepare_workdir(task, workdir)
            if self.cancelled.is_set():
                raise _Cancelled
            self._activity(group, {"kind": "workspace", "detail": "Pristine workdir verified"})
            if group in {"C", "C1"}:
                self._activity(group, {"kind": "map", "detail": "Building the repository index"})
            elif group == "B0":
                self._activity(group, {"kind": "assemble", "detail": "Assembling the whole-repository prompt"})
            elif group == "R":
                self._activity(group, {"kind": "repl_start", "detail": "Starting the RLM REPL"})
            else:
                name = self.kernel.name if self.kernel is not None else "Pi"
                self._activity(group, {"kind": "pi_start", "detail": f"Starting {name}"})
            profile = self.runtime.profile
            llm = ProxyClient(port=port, model=profile.model, timeout_s=profile.client_timeout_s)
            ctx = RunContext(self.path, self.ledger, llm, pi,
                             small_window=self.spec.small_window, big_window=self.spec.big_window, port=port,
                             rlm=self.rlm, cancelled=self.cancelled, techniques=self.spec.techniques,
                             profile=profile, kernel=self.kernel, isolation=self.isolation,
                             test_isolation=self.test_isolation)
            run_agent(ctx, task, workdir, row, on_event=lambda event: self._activity(group, event),
                      run_check=self._check if self.spec.test_command else None, recorder=recorder)
        except _Cancelled:
            pass
        except _KernelUnavailable as exc:
            row.error = str(exc)
        except BudgetExhausted:
            row.error = "Budget exhausted"
        except subprocess.SubprocessError as exc:
            row.error = self.kernel_error if isinstance(pi, PiRunner) else type(exc).__name__
        except Exception as exc:
            row.error = str(exc) or type(exc).__name__

        if workdir is not None and workdir.is_dir() and not workdir.is_symlink():
            try:
                row.meta.update(asdict(changes(self.pristine, workdir, self.path)))
                if self.spec.test_command and not self.cancelled.is_set():
                    self._activity(group, {"kind": "run_tests", "detail": "Grading the final workdir"})
                    result = self._grade(workdir)
                    row.meta["test"] = result
                    row.success = result["success"]
            except _Cancelled:
                pass
            except (OSError, ValueError) as exc:
                row.error = row.error or str(exc)
        if workdir is not None:
            shutil.rmtree(workdir.parent, ignore_errors=True)

        row.secs = time.monotonic() - started
        entries = self._account(row)
        if group in {"C", "C1"} and not row.meta.get("trace"):
            row.meta["trace"] = self.active_trace[group].copy()
        if self.cancelled.is_set():
            row.error = "Cancelled"
            return row, "cancelled"
        if any(entry.get("budget_exhausted") for entry in entries):
            row.error = "Budget exhausted"
            return row, "budget_exhausted"
        if group in {"C", "C1", "R"}:
            calls, usd = config.Budget().c_task_caps(row.meta.get("regions", 0))
            if row.n_calls > calls or self.runtime.profile.has_price and row.cost_usd > usd:
                row.error = "Task budget exhausted"
                return row, "budget_exhausted"
        row.error = infra_error(entries) or row.error
        return row, "failed" if row.error else "completed"

    def _account(self, row: RunResult) -> list[dict]:
        entries = self.ledger.attempt_entries(row.run_id)
        account = summarize(entries)
        row.n_calls, row.cost_usd = account["n_calls"], account["cost_usd"]
        row.max_prompt_tokens, row.rejected_calls = account["max_prompt_tokens"], account["rejected"]
        row.meta.update(call_series=entries, max_delivered_tokens=account["max_delivered_tokens"],
                        unmetered_calls=account["unmetered"])
        if estimated := account.get("usage_estimated"):
            row.meta["estimated_usage_calls"] = estimated
        return entries

    def _save_row(self, row: RunResult, status: str) -> None:
        payload = self.redact.json(asdict(row))
        diff = payload["meta"]["diff"].encode()
        if len(diff) > DIFF_LIMIT:
            payload["meta"].update(diff=diff[:DIFF_LIMIT].decode(errors="ignore"), diff_truncated=True)
        row = RunResult(**payload)
        with self.lock:
            self._append("results.jsonl", payload)
            self.rows[row.group] = row
            self.state["groups"][row.group].update(status=status, finished_at=time.time(), error=row.error)
            self._event(row.group, "finished", status=status, success=row.success, error=row.error)
            self._save()

    def _schedule(self, task: Task, port: int) -> None:
        groups = iter(self.spec.groups)
        pending: set[Future] = set()
        workers = min(self.spec.concurrency, len(self.spec.groups))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            try:
                while True:
                    while len(pending) < workers and not self.cancelled.is_set() and not self._budget_spent():
                        if (group := next(groups, None)) is None:
                            break
                        pending.add(pool.submit(self._group, group, task, port))
                    if not pending:
                        break
                    done, pending = wait(pending, return_when=FIRST_COMPLETED)
                    for future in done:
                        self._save_row(*future.result())
            except KeyboardInterrupt:
                self.cancel()
                for future in pending:
                    self._save_row(*future.result())

    def _finish(self, status: str, error: str = "") -> dict:
        self.state["error"] = self.redact.text(error)
        for group in self.spec.groups:
            if group not in self.rows:
                row = self._new_row(group)
                row.error = error or status.replace("_", " ")
                self._save_row(row, status)
        # A killed Pi may have a request which finishes after its group has stopped.
        for row in self.rows.values():
            self._account(row)
        _write(self.path / "results.jsonl", "".join(_json(self.redact.json(asdict(row))) for row in self.rows.values()))
        report = comparison_report(self.state, self.rows, status)
        _write(self.path / "report.json", _json(report))
        _write(self.path / "report.md", markdown(report))
        self.state.update(status=status, finished_at=time.time())
        self._save()
        return report

    def run(self) -> dict:
        with self.lock:
            if self.state["status"] == "cancelled":
                return json.loads((self.path / "report.json").read_text(encoding="utf-8"))
            if self.state["status"] != "queued":
                raise ValueError("This comparison job has already started")
            self.state.update(status="running", started_at=time.time())
            self._save()
        status, error = "completed", ""
        try:
            if self._budget_spent():
                status = "budget_exhausted"
            elif self.runtime.profile.needs_key and not self.runtime.api_key:
                auth = self.runtime.profile.api_key_env or "A key file"
                status, error = "failed", f"infra: {auth} is required to run a comparison"
            else:
                self._run()
                if self._budget_spent():
                    status = "budget_exhausted"
        except (KeyboardInterrupt, _Cancelled):
            self.cancelled.set()
        except Exception as exc:
            status, error = "failed", str(exc) or type(exc).__name__
        finally:
            shutil.rmtree(self.path / "pi", ignore_errors=True)
        with self.lock:
            if self.cancelled.is_set():
                status, error = "cancelled", "Cancelled"
            return self._finish(status, error)

    def _run(self) -> None:
        tree_hash = self.source.stage(self.pristine, omit=self.omit)
        repo = {"kind": "path", "path": str(self.pristine), "tree_sha256": tree_hash}
        task = _task(self.spec, self.id, repo=repo)
        with self.lock:
            self.state["repo"] = {**repo, "path": "pristine"}
            self._save()
        if self.cancelled.is_set():
            raise _Cancelled
        if self.spec.test_command:
            self.work.mkdir(parents=True, exist_ok=True)
            with TemporaryDirectory(prefix=".baseline-", dir=self.work) as temp:
                workdir = prepare_workdir(task, Path(temp) / self.source.package_name)
                baseline = self._grade(workdir)
            with self.lock:
                self.state["baseline"] = baseline
                self._save()
        if self.cancelled.is_set():
            raise _Cancelled
        windows = {info["run_id"]: info["window"] for info in self.state["groups"].values()}
        with make_server(0, self.runtime.api_key, self.ledger, self.spec.budget_usd,
                         upstream_base_url=self.runtime.upstream_base_url, job_windows=windows,
                         cancelled=self.cancelled, on_call=self._call, profile=self.runtime.profile) as server:
            thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
            thread.start()
            try:
                self._schedule(task, server.server_port)
            finally:
                server.shutdown()
                thread.join()


class _Cancelled(Exception):
    pass


class _KernelUnavailable(RuntimeError):
    pass


def run_compare(spec: CompareSpec, job_dir: Path | None = None, *, runtime: CompareRuntime | None = None) -> dict:
    return ComparisonJob(spec, job_dir, runtime=runtime).run()
