"""Run benchmark conditions in fresh workdirs and persist each graded attempt."""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from collections.abc import Callable, Collection, Mapping
from dataclasses import asdict, dataclass, replace
from itertools import product
from pathlib import Path
from typing import BinaryIO

from ases import config, platform, tokens
from ases.agents.audit import outside_access
from ases.agents.isolation import Isolation, work_root
from ases.agents.kernels import Kernel, KernelSelection
from ases.agents.local import AgentReplyTruncated
from ases.agents.opencode import LocalOpenCodeRunner
from ases.agents.pi import LocalPiRunner, PiRunner, cleanup, scaled
from ases.agents.rlm import DockerRepl, LocalRepl, RLMRunner
from ases.core.grep import TOOLS_VERSION
from ases.core.handoff import HandoffRecorder
from ases.core.messages import ProtocolVersion
from ases.core.techniques import Techniques
from ases.core.tools import TestRun
from ases.core.trace import TraceRecorder
from ases.gateway.client import LLMClient, ReplyTruncated
from ases.knowledge import IndexProfile
from ases.ledger import Ledger, summarize
from ases.models import ModelProfile, model_identity
from ases.platform import open_locked, rmtree
from ases.privacy import SecretRedactor
from ases.repository import excluded, scan_sources, source_documents

from .grade import grade
from .real import python_files
from .schema import QA_ONLY_GROUPS, QA_TYPES, SYNTHDOCS_TYPES, RunResult, Task, TaskType, complete_records
from .synth.tasks import prepare_workdir

GROUPS = ("A", "B", "B0", "C", "C1", "R")
CORE_GROUPS = {"C", "C1"}
_READ_SUFFIX = "Reply with your reasoning briefly, then a final line ANSWER={answer_format}."
_EDIT_SUFFIX = "When finished, reply with a one-paragraph summary of the change."
_SEED_BUDGET_ERROR = "infra: seed budget exhausted"
_LOG = logging.getLogger(__name__)
# Upstream statuses that say nothing about the agent (billing, auth, provider outage).
INFRA_STATUSES = {401, 402, 403, 500, 502, 503, 504}


def infra_error(entries: list[dict], *, rate_limits: bool = False) -> str:
    """Summarize provider failures. Formal runs also recognize unmarked upstream 429s."""
    bad = sorted({status for entry in entries
                  if not entry.get("budget_exhausted")
                  and ((status := entry.get("status")) in INFRA_STATUSES
                       or status == 429 and (rate_limits or entry.get("rate_limited")))})
    return f"infra: upstream {','.join(map(str, bad))}" if bad else ""
# B0 reasons in its single reply; a short cap truncates it before the ANSWER line (seen in the
# R2 pilot at 2000), which would handicap the baseline rather than measure it.
B0_MAX_OUTPUT = 8192


@dataclass(frozen=True)
class RunPlan:
    """The eligible conditions, selected techniques, and pins for a formal experiment."""

    techniques: Mapping[tuple[str, TaskType], Techniques]
    protocol_sha256: str
    model_id_sha256: str
    core_caps: tuple[int, float]

    def identity(self) -> dict[str, str]:
        return {"formal_protocol_sha256": self.protocol_sha256, "model_id_sha256": self.model_id_sha256}


@dataclass
class RunContext:
    exp_dir: Path
    ledger: Ledger
    llm: LLMClient
    pi: Kernel | None
    small_window: int = config.SMALL_WINDOW
    big_window: int = config.BIG_WINDOW
    port: int = config.PROXY_PORT
    keep_workdirs: bool = False
    git_commit: str = ""
    rlm: RLMRunner | None = None
    cancelled: threading.Event | None = None
    record_handoffs: bool = False
    index_profile: IndexProfile | None = None
    protocol: ProtocolVersion | None = None
    techniques: Techniques = Techniques()
    profile: ModelProfile | None = None
    redact: SecretRedactor | None = None
    kernel: KernelSelection | None = None
    isolation: Isolation | None = None
    test_isolation: Isolation | None = None
    omit_paths: tuple[Path, ...] = ()
    plan: RunPlan | None = None

    def __post_init__(self) -> None:
        self.techniques = self.techniques.with_aliases(index_profile=self.index_profile, protocol=self.protocol)

    @property
    def priced(self) -> bool:
        return self.profile.has_price if self.profile is not None else config.MODEL in config.PRICING

    @property
    def local_isolation(self) -> Isolation | None:
        if self.isolation is not None:
            return self.isolation
        if isinstance(self.pi, (LocalPiRunner, LocalOpenCodeRunner)):
            return self.pi.isolation
        return None

    def kernel_meta(self) -> dict:
        meta = {} if self.kernel is None else {"kernel": self.kernel.name, "kernel_version": self.kernel.version}
        if (isolation := self.local_isolation) is not None:
            meta["isolation"] = isolation.mode
        return meta


def _run_id(group: str, task: Task, rep: int) -> str:
    if group not in GROUPS:
        raise ValueError(f"Unknown benchmark group: {group!r}")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", task.id) or rep < 0:
        raise ValueError(f"Invalid task id or repetition: {task.id!r}, {rep}")
    return f"{group}-{task.id}-r{rep}"


def task_prompt(task: Task) -> str:
    suffix = _EDIT_SUFFIX
    if task.type == "U2":
        suffix = "Ground your answer in the repository."
        if answer_format := task.meta.get("answer_format"):
            suffix += f" Use this answer format: {answer_format}"
    elif task.type == "T7":
        suffix = ('Briefly explain your findings, then give a final line with the complete set, for example '
                  'ANSWER=["shop.module.function", "key:config/module.toml#section.setting"]. Use ANSWER=[] '
                  'if you find no violations.')
    elif task.type in QA_TYPES:
        answer_format = {
            "T6": "<comma-separated list of module.name>",
            "R6": "<comma-separated dotted names>",
        }.get(task.type, "<integer>")
        suffix = _READ_SUFFIX.format(answer_format=answer_format)
    return task.prompt + "\n\n" + suffix


def user_b0_output(window: int) -> int:
    return min(B0_MAX_OUTPUT, max(1, window // 5))


def _b0_paths(task: Task, workdir: Path) -> list[Path]:
    if task.repo and task.repo.get("kind") == "real":
        return python_files(workdir, task.repo["name"])
    return sorted(path for path in (workdir / "shop").rglob("*") if path.is_file())


@dataclass(frozen=True)
class WholeRepoPrompt:
    content: str | None
    max_output: int
    estimated_prompt_tokens: int | None = None
    skipped_files: tuple[str, ...] = ()


def whole_repo_prompt(task: Task, workdir: Path, window: int, profile: ModelProfile | None, *,
                      all_sources: bool = False, omit: tuple[Path, ...] = ()) -> WholeRepoPrompt:
    whole_repo = all_sources or task.type == "U2" or task.type in SYNTHDOCS_TYPES
    output = user_b0_output(window) if whole_repo else B0_MAX_OUTPUT
    if profile is not None and not profile.builtin:
        output = profile.output_limit(user_b0_output(window), window)
    prompt = task_prompt(task)
    if whole_repo:
        scan = scan_sources(workdir, prompt, limit=window - output, omit=omit)
        return WholeRepoPrompt(scan.content, output, scan.prompt_tokens, tuple(scan.skipped_files))
    blocks = [f"### {path.relative_to(workdir).as_posix()}\n{path.read_text(encoding='utf-8')}"
              for path in _b0_paths(task, workdir)
              if not any(path.is_relative_to(omitted) for omitted in omit)]
    content = "\n\n".join([*blocks, prompt])
    return WholeRepoPrompt(content if tokens.estimate(content) + output <= window else None, output)


def _rlm_sources(task: Task, workdir: Path) -> tuple[dict[str, str], list[str]]:
    context, skipped = {}, []
    if task.type == "U2" or task.type in SYNTHDOCS_TYPES:
        for relative, text in source_documents(workdir):
            if text is None:
                skipped.append(relative.as_posix())
            else:
                context[relative.as_posix()] = text
        return context, skipped

    root = workdir.resolve()
    for path in _b0_paths(task, workdir):
        relative = path.relative_to(workdir)
        target = path.resolve()
        if (not target.is_relative_to(root) or any(excluded(part) for part in relative.parts)
                or any(excluded(part) for part in target.relative_to(root).parts)):
            skipped.append(relative.as_posix())
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeError:
            text = None
        if text is None or "\0" in text:
            skipped.append(relative.as_posix())
        else:
            context[relative.as_posix()] = text
    return context, skipped


def run_techniques(selection: Techniques, group: str, task: Task, regions: int = 0) -> Techniques:
    if group not in CORE_GROUPS:
        return Techniques().for_run(multi_agent=False, qa=task.type in QA_TYPES)
    if selection.merge != "auto":
        from ases.core.answer_review import AUDIT_TYPES

        if task.type not in AUDIT_TYPES:
            raise ValueError("explicit merge requires tasks of type T6, T7 or R6")
    synthdocs = task.type in SYNTHDOCS_TYPES
    return selection.for_run(default_index="knowledge" if synthdocs else "code",
                             default_protocol="v2" if synthdocs else "v1", multi_agent=group == "C",
                             qa=task.type in QA_TYPES, regions=regions)


def validate_techniques(selection: Techniques, groups: Collection[str], tasks: Collection[Task]) -> None:
    for group in groups:
        for task in tasks:
            run_techniques(selection, group, task)


def _run_metadata(ctx: RunContext, group: str, task: Task) -> dict:
    tool_meta = {"tools_version": TOOLS_VERSION} if group in CORE_GROUPS else {}
    if ctx.plan is not None:
        techniques = ctx.plan.techniques[group, task.type]
        return {"protocol": techniques.protocol, "techniques": techniques.to_dict(),
                **ctx.kernel_meta(), **ctx.plan.identity(), **tool_meta}
    techniques = run_techniques(ctx.techniques, group, task)
    version = techniques.protocol if group in CORE_GROUPS else ctx.techniques.protocol
    return {"protocol": "v1" if version == "auto" else version, "techniques": techniques.to_dict(),
            **ctx.kernel_meta(), **tool_meta}


def run_agent(ctx: RunContext, task: Task, workdir: Path, result: RunResult, *,
              on_event: Callable[[dict], None] | None = None,
              run_check: Callable[[Path], TestRun] | None = None,
              recorder: HandoffRecorder | None = None) -> None:
    group, run_id = result.group, result.run_id
    window = ctx.big_window if group in {"B", "B0"} else ctx.small_window
    if ctx.profile is not None:
        ctx.profile.check_window(group, window)
    result.meta["window"] = window
    result.meta.update(_run_metadata(ctx, group, task))
    selection = result.meta["techniques"]
    techniques = ctx.plan.techniques[group, task.type] if ctx.plan is not None else ctx.techniques
    synthdocs = task.type in SYNTHDOCS_TYPES
    prompt = task_prompt(task)
    if group in {"A", "B"}:
        if ctx.pi is None:
            raise ValueError("Install Pi or OpenCode with scripts/setup_source.sh to run group " + group)
        tools = "read,grep,find,ls" if task.tools_mode == "readonly" else None
        audit = ctx.local_isolation is not None
        if audit:
            result.meta["outside_access"] = []
        try:
            outcome = ctx.pi.run(workdir, prompt, scaled(window, tools=tools), run_id=run_id)
        except AgentReplyTruncated as exc:
            if audit:
                result.meta["outside_access"] = outside_access(exc.log_path, workdir, ctx.exp_dir)
            raise
        if audit and outcome.log_path.is_file():
            result.meta["outside_access"] = outside_access(outcome.log_path, workdir, ctx.exp_dir)
        result.answer_text = outcome.final_text
        if not result.answer_text.strip():
            entries = ctx.ledger.attempt_entries(run_id)
            if entries and entries[-1].get("reply_truncated"):
                raise ReplyTruncated()
        kernel_name = ctx.kernel.name if ctx.kernel is not None else "Pi"
        if ctx.record_handoffs and kernel_name != "opencode":
            result.meta["pi_log_dir"] = outcome.log_path.parent.name
        if outcome.timed_out or outcome.exit_code:
            result.error = f"{kernel_name} timed out" if outcome.timed_out else f"{kernel_name} exited {outcome.exit_code}"
    elif group == "B0":
        whole = whole_repo_prompt(task, workdir, window, ctx.profile, all_sources=ctx.plan is not None,
                                  omit=ctx.omit_paths)
        if whole.estimated_prompt_tokens is not None:
            result.meta.update(skipped_files=list(whole.skipped_files), estimated_prompt_tokens=whole.estimated_prompt_tokens)
        if ctx.plan is not None and whole.skipped_files:
            result.error = "B0 whole-repository prompt would skip files"
            return
        if whole.content is None:
            result.error = (f"B0 whole-repository prompt exceeds the {window:,}-token big window "
                            f"({whole.estimated_prompt_tokens:,} estimated input + {whole.max_output:,} reserved output)"
                            if task.type == "U2" else "repo exceeds window")
            return
        reply = ctx.llm.chat([{"role": "user", "content": whole.content}],
                             run_id=run_id, window=window, max_tokens=whole.max_output)
        result.answer_text = reply.text
        choices = reply.raw.get("choices") if isinstance(reply.raw, dict) else None
        if isinstance(choices, list) and choices and isinstance(choices[0], dict):
            result.meta["finish_reason"] = choices[0].get("finish_reason")
    elif group == "R":
        if task.type not in QA_TYPES:
            raise ValueError("R is available only for QA")
        calls, usd = config.Budget().c_task_caps(0)
        ctx.ledger.set_run_caps(run_id, (calls, usd))
        result.meta.update(max_llm_calls=calls, max_cost_usd=usd)
        context, skipped = _rlm_sources(task, workdir)
        runner = ctx.rlm or RLMRunner()
        if (isolation := ctx.local_isolation) is not None and isinstance(runner.repl, DockerRepl):
            runner = replace(runner, repl=LocalRepl(isolation))
        outcome = runner.run(context, prompt, llm=ctx.llm, run_id=run_id, window=window,
                             answer_line=task.type != "U2", cancelled=ctx.cancelled, on_event=on_event)
        result.answer_text, result.error = outcome.answer_text, outcome.error
        result.meta.update(trace=outcome.trace, skipped_files=skipped)
    else:
        try:
            from ases.core.orchestrator import solve
        except ImportError:
            result.error = "C not available"
            return

        def set_run_caps(regions: int) -> None:
            result.meta["regions"] = regions
            if ctx.plan is not None:
                caps = ctx.plan.core_caps
            else:
                result.meta["techniques"] = run_techniques(techniques, group, task, regions).to_dict()
                caps = None
                if (synthdocs or selection["sweep"] == "on" or regions > config.SWEEP_MIN_REGIONS
                        or group == "C" and selection.get("recursive") == "on"):
                    caps = config.Budget().c_task_caps(regions)
            if caps is not None:
                result.meta.update(max_llm_calls=caps[0], max_cost_usd=caps[1])
            ctx.ledger.set_run_caps(run_id, caps)

        edit_meta = {"baseline_failures": task.meta["baseline_failures"]} if task.type == "R4" else {}
        public_task = replace(task, prompt=prompt, meta=edit_meta, hidden_tests={}, answer=None)
        options = ({"standalone": True, "on_event": on_event, "run_check": run_check}
                   if task.type in {"U1", "U2"} else {})
        if recorder is not None:
            options["recorder"] = recorder
        if techniques != Techniques():
            options["techniques"] = techniques
        if ctx.plan is not None:
            options["max_calls"] = ctx.plan.core_caps[0]
        if selection["protocol"] == "v2":
            options.update(protocol="v2", state_dir=ctx.exp_dir)
        if ctx.test_isolation is not None:
            options["test_isolation"] = ctx.test_isolation
        if platform.WINDOWS and ctx.cancelled is not None:
            options["cancelled"] = ctx.cancelled
        protocol_name = selection.get("protocol", "") if isinstance(selection, dict) else ""
        trace = TraceRecorder(ctx.exp_dir / "traces" / f"{run_id}.json", run_id, window=window,
                              protocol=str(protocol_name or ""),
                              redact=ctx.redact.text if ctx.redact is not None else None,
                              ledger=ctx.ledger, git_commit=ctx.git_commit,
                              model_info=model_identity(ctx.profile))
        if selection["index"] == "knowledge":
            from ases.core.index_cache import load_or_build

            options["index"] = load_or_build(workdir, ctx.exp_dir, run_id=run_id, window=window,
                                             profile="knowledge", trace=trace, trigger="knowledge")
        options["trace"] = trace
        outcome = None
        try:
            outcome = solve(public_task, workdir, llm=ctx.llm, pi=ctx.pi, run_id=run_id, window=window,
                            multi_agent=group == "C", on_region_count=set_run_caps, **options)
        finally:
            trace.finalize(outcome="ok" if outcome is not None and not outcome.meta.get("error") else "error")
        result.answer_text = outcome.answer_text
        result.meta.update(outcome.meta)
        if ctx.plan is not None:
            # The solver omits settings it does not use, such as split on edit tasks.
            result.meta["techniques"] = selection
        result.error = str(outcome.meta.get("error", ""))


def run_one(group: str, task: Task, ctx: RunContext, *, rep: int = 0) -> RunResult | None:
    """Run and grade one condition, skipping QA-only groups for edit tasks."""
    run_id = _run_id(group, task, rep)
    if not _eligible(group, task, ctx.plan):
        return None
    local = ctx.local_isolation is not None
    workdir = (work_root(ctx.exp_dir) if local else ctx.exp_dir / "work") / run_id
    docker = not local and isinstance(ctx.pi, PiRunner) and (
        group in {"A", "B"} or group == "C" and task.type not in QA_TYPES)
    remove_workdir = cleanup if docker else rmtree
    started = time.monotonic()
    # Ledger entries of earlier attempts (same run_id, e.g. an infra re-run) are not this run's.
    attempt = time.time()
    ctx.ledger.set_attempt_start(run_id, attempt)
    row = RunResult(task.id, group, run_id, False, meta=_run_metadata(ctx, group, task))
    redact = ctx.redact.text if ctx.redact is not None else str
    recorder = None
    if ctx.record_handoffs:
        row.meta["attempt_start"] = attempt
        if group in {"C", "C1"}:
            recorder = HandoffRecorder(ctx.exp_dir / "handoffs" / f"{run_id}.jsonl", run_id, redact=redact)
    prepared = False
    try:
        # A previous interruption can leave a partially edited worktree.
        if workdir.is_symlink():
            raise ValueError("Run directory is a symlink")
        if workdir.exists():
            remove_workdir(workdir)
        if task.repo and task.repo.get("kind") == "path":
            private = ctx.profile.private_paths() if ctx.profile is not None else ()
            prepare_workdir(task, workdir, omit=(*private, *ctx.omit_paths))
        else:
            prepare_workdir(task, workdir)
        prepared = True
        if ctx.cancelled is None or not ctx.cancelled.is_set():
            run_agent(ctx, task, workdir, row, recorder=recorder)
        if not row.error and (ctx.cancelled is None or not ctx.cancelled.is_set()):
            if group == "R" and task.type == "U2":
                row.success = None
            else:
                row.success, detail = grade(task, row.answer_text, workdir, isolation=ctx.test_isolation,
                                            cancelled=ctx.cancelled)
                row.meta["grade_detail"] = redact(detail)[-500:]
    except Exception as exc:
        detail = redact(repr(exc))
        row.error = ("infra: " + detail if not prepared or isinstance(exc, OSError) else detail)[:500]
    finally:
        if not ctx.keep_workdirs and workdir.is_dir() and not workdir.is_symlink():
            try:
                remove_workdir(workdir)
            except OSError as exc:
                # Preserve a completed grading decision even if the checkout needs manual cleanup.
                row.meta["cleanup_error"] = redact(repr(exc))[:500]
                _LOG.warning("Could not clean run directory %s", redact(str(workdir)))

    # All helper calls are charged to the parent task.
    entries = ctx.ledger.entries(run_id, family=True, since=attempt)
    summary = summarize(entries)
    row.n_calls = summary["n_calls"]
    row.cost_usd = summary["cost_usd"]
    row.max_prompt_tokens = summary["max_prompt_tokens"]
    row.rejected_calls = summary["rejected"]
    row.meta["accepted_max_prompt_tokens"] = max(
        (entry.get("prompt_tokens", 0) for entry in entries
         if not entry.get("rejected") and 200 <= entry.get("status", 200) < 300), default=0)
    infra = infra_error(entries, rate_limits=ctx.plan is not None)
    if infra and not row.success:
        # Not an agent failure: excluded from the statistics and re-run on resume.
        row.error = infra
    row.meta["max_delivered_tokens"] = summary["max_delivered_tokens"]
    row.meta["unmetered_calls"] = summary["unmetered"]
    if estimated := summary.get("usage_estimated"):
        row.meta["estimated_usage_calls"] = estimated
    row.meta["prompt_tokens_total"] = summary["prompt_tokens"]
    row.meta["completion_tokens_total"] = summary["completion_tokens"]
    row.meta["cache_hit_total"] = summary["cache_hit"]
    if ctx.git_commit:
        row.meta["git_commit"] = ctx.git_commit
    if group in {"C", "C1", "R"}:
        calls, usd = ctx.plan.core_caps if ctx.plan is not None else config.Budget().c_task_caps(0)
        if (ctx.priced and row.cost_usd > row.meta.get("max_cost_usd", usd)
                or row.n_calls > row.meta.get("max_llm_calls", calls)
                or any(entry.get("budget_exhausted") for entry in entries)):
            row.success = False
            row.error = "budget exhausted"
    if ctx.plan is not None and any(entry.get("budget_scope") == "job" for entry in entries):
        if ctx.cancelled is not None:
            ctx.cancelled.set()
        row.success = False
        row.error = _SEED_BUDGET_ERROR
    row.secs = time.monotonic() - started
    return RunResult(**ctx.redact.json(asdict(row))) if ctx.redact is not None else row


def _eligible(group: str, task: Task, plan: RunPlan | None) -> bool:
    if plan is not None:
        return (group, task.type) in plan.techniques
    return group not in QA_ONLY_GROUPS or task.type in QA_TYPES


def _completed(stream: BinaryIO, selection: Techniques = Techniques(), tasks: Mapping[str, Task] | None = None,
               groups: Collection[str] = (), *, retry_infra: bool = True, plan: RunPlan | None = None) -> set[str]:
    """Check saved run settings and recover an interrupted final append."""
    stream.seek(0)
    ids: set[str] = set()
    identity = plan.identity() if plan is not None else {}
    for record in complete_records(stream, repair_tail=True):
        infra = str(record.get("error", "")).startswith("infra:")
        group = record.get("group")
        task = tasks.get(record["task_id"]) if tasks is not None and group in groups else None
        meta = record.get("meta", {})
        if plan is not None and (task is None or not _eligible(group, task, plan)
                                 or any(meta.get(key) != value for key, value in identity.items())):
            raise ValueError("Cannot resume results outside the frozen formal protocol")
        if task is not None:
            version = meta.get("protocol", "v1")
            if plan is not None or group in CORE_GROUPS:
                regions = meta.get("regions", 0)
                current = (plan.techniques[group, task.type] if plan is not None
                           else run_techniques(selection, group, task, regions))
                previous = meta.get("techniques")
                if previous is None and plan is None:
                    default_index = "knowledge" if task.type in SYNTHDOCS_TYPES else "code"
                    # A legacy infra failure may have ended before the index profile was recorded.
                    index = meta.get("index_profile", current.index if infra else default_index)
                    previous = run_techniques(Techniques(index=index, protocol=version), group, task, regions)
                if previous is None or Techniques.parse(previous).for_resume() != current.for_resume():
                    raise ValueError("Cannot resume results with different techniques")
                if plan is not None and version != current.protocol:
                    raise ValueError("Cannot resume results with a different protocol")
            elif version != ("v1" if selection.protocol == "auto" else selection.protocol):
                raise ValueError("Cannot resume results with a different protocol")
        if retry_infra and infra:
            ids.discard(record["run_id"])
        else:
            ids.add(record["run_id"])
    return ids


def run_many(groups: list[str], tasks: list[Task], ctx: RunContext, *, reps: int = 1,
             concurrency: int = 2, budget_usd: float = 10.0, results_path: Path,
             keep_workdirs: bool | None = None, retry_infra: bool = True,
             run_ids: Collection[str] | None = None, stop_scheduling: threading.Event | None = None,
             on_start: Callable[[str, str, Task, int], None] | None = None,
             on_result: Callable[[RunResult], None] | None = None) -> list[RunResult]:
    """Append new results as they finish and return the rows produced by this call."""
    if concurrency < 1 or reps < 1 or budget_usd < 0:
        raise ValueError("Expected positive reps and concurrency and nonnegative budget")
    if platform.WINDOWS:
        ids = {task.id for task in tasks}
        if len({name.casefold() for name in ids}) != len(ids):
            raise ValueError("Task IDs must be distinct on a case-insensitive filesystem")
    if keep_workdirs is not None:
        ctx = replace(ctx, keep_workdirs=keep_workdirs)
    if "R" in groups and ctx.cancelled is None:
        ctx = replace(ctx, cancelled=threading.Event())
    jobs = product(range(reps), tasks, groups)
    if ctx.plan is None:
        validate_techniques(ctx.techniques, groups, tasks)
    results_path.parent.mkdir(parents=True, exist_ok=True)
    rows: list[RunResult] = []
    lock = threading.Lock()

    def cancelled() -> bool:
        return ctx.cancelled is not None and ctx.cancelled.is_set()

    def stopped() -> bool:
        return cancelled() or stop_scheduling is not None and stop_scheduling.is_set()

    # One coordinator per results file, including concurrent invocations of the CLI.
    with open_locked(results_path, "a+b") as stream:
        claimed = _completed(stream, ctx.techniques, {task.id: task for task in tasks}, groups,
                             retry_infra=retry_infra, plan=ctx.plan)

        def execute(run_id: str, group: str, task: Task, rep: int) -> None:
            if stopped():
                return
            if ctx.priced and ctx.ledger.total_cost() >= budget_usd:
                _LOG.warning("Experiment budget exhausted before %s-%s-r%s", group, task.id, rep)
                return
            if on_start is not None:
                on_start(run_id, group, task, rep)
            row = run_one(group, task, ctx, rep=rep)
            if (row is not None and (not cancelled() or row.error == _SEED_BUDGET_ERROR)
                    and not (group == "R" and row.error == "RLM cancelled")):
                encoded = (json.dumps(asdict(row), ensure_ascii=False) + "\n").encode("utf-8")
                with lock:
                    stream.write(encoded)
                    stream.flush()
                    rows.append(row)
                    if on_result is not None:
                        on_result(row)

        with ThreadPoolExecutor(max_workers=concurrency) as pool:
            pending = set()
            try:
                for rep, task, group in jobs:
                    if stopped():
                        break
                    run_id = _run_id(group, task, rep)
                    if (run_id in claimed or run_ids is not None and run_id not in run_ids
                            or not _eligible(group, task, ctx.plan)):
                        continue
                    if ctx.priced and ctx.ledger.total_cost() >= budget_usd:
                        _LOG.warning("Experiment budget exhausted; stopping scheduling")
                        break
                    pending.add(pool.submit(execute, run_id, group, task, rep))
                    claimed.add(run_id)
                    if len(pending) == concurrency:
                        done, pending = wait(pending, return_when=FIRST_COMPLETED)
                        for completed in done:
                            completed.result()
                for future in pending:
                    future.result()
            except KeyboardInterrupt:
                if ctx.cancelled is not None:
                    ctx.cancelled.set()
                raise
    return rows
