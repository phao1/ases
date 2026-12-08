"""Run benchmark conditions in fresh workdirs and persist each graded attempt."""

from __future__ import annotations

import fcntl
import json
import logging
import re
import shutil
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from collections.abc import Callable, Collection, Mapping
from dataclasses import asdict, dataclass, replace
from itertools import product
from pathlib import Path
from typing import BinaryIO

from ases import config, tokens
from ases.agents.pi import LocalPiRunner, PiRunner, cleanup, scaled
from ases.agents.rlm import RLMRunner
from ases.core.handoff import HandoffRecorder
from ases.core.messages import ProtocolVersion
from ases.core.techniques import Techniques
from ases.core.tools import TestRun
from ases.gateway.client import LLMClient
from ases.knowledge import IndexProfile
from ases.ledger import Ledger
from ases.repository import excluded, scan_sources, source_documents

from .grade import grade
from .real import python_files
from .schema import QA_ONLY_GROUPS, QA_TYPES, SYNTHDOCS_TYPES, RunResult, Task
from .synth.tasks import prepare_workdir

GROUPS = ("A", "B", "B0", "C", "C1", "R")
CORE_GROUPS = {"C", "C1"}
_READ_SUFFIX = "Reply with your reasoning briefly, then a final line ANSWER={answer_format}."
_EDIT_SUFFIX = "When finished, reply with a one-paragraph summary of the change."
_LOG = logging.getLogger(__name__)
# Upstream statuses that say nothing about the agent (billing, auth, provider outage).
INFRA_STATUSES = {401, 402, 403, 500, 502, 503, 504}


def infra_error(entries: list[dict]) -> str:
    """`infra: upstream <status>` if any call of the run hit a provider-side failure, else ""."""
    bad = sorted({e.get("status") for e in entries if e.get("status") in INFRA_STATUSES})
    return f"infra: upstream {','.join(map(str, bad))}" if bad else ""
# B0 reasons in its single reply; a short cap truncates it before the ANSWER line (seen in the
# R2 pilot at 2000), which would handicap the baseline rather than measure it.
B0_MAX_OUTPUT = 8192


@dataclass
class RunContext:
    exp_dir: Path
    ledger: Ledger
    llm: LLMClient
    pi: PiRunner | LocalPiRunner | None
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

    def __post_init__(self) -> None:
        self.techniques = self.techniques.with_aliases(index_profile=self.index_profile, protocol=self.protocol)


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
        return Techniques().resolve(multi_agent=False, qa=task.type in QA_TYPES)
    synthdocs = task.type in SYNTHDOCS_TYPES
    return selection.resolve(default_index="knowledge" if synthdocs else "code",
                             default_protocol="v2" if synthdocs else "v1", multi_agent=group == "C",
                             qa=task.type in QA_TYPES, regions=regions)


def _run_metadata(ctx: RunContext, group: str, task: Task) -> dict:
    techniques = run_techniques(ctx.techniques, group, task)
    version = techniques.protocol if group in CORE_GROUPS else ctx.techniques.protocol
    return {"protocol": "v1" if version == "auto" else version, "techniques": asdict(techniques)}


def run_agent(ctx: RunContext, task: Task, workdir: Path, result: RunResult, *,
              on_event: Callable[[dict], None] | None = None,
              run_check: Callable[[Path], TestRun] | None = None,
              recorder: HandoffRecorder | None = None) -> None:
    group, run_id = result.group, result.run_id
    window = ctx.big_window if group in {"B", "B0"} else ctx.small_window
    result.meta["window"] = window
    result.meta.update(_run_metadata(ctx, group, task))
    selection = result.meta["techniques"]
    synthdocs = task.type in SYNTHDOCS_TYPES
    prompt = task_prompt(task)
    if group in {"A", "B"}:
        if ctx.pi is None:
            raise ValueError("Pi runner required for group " + group)
        tools = "read,grep,find,ls" if task.tools_mode == "readonly" else None
        outcome = ctx.pi.run(workdir, prompt, scaled(window, tools=tools), run_id=run_id)
        result.answer_text = outcome.final_text
        if ctx.record_handoffs:
            result.meta["pi_log_dir"] = outcome.log_path.parent.name
        if outcome.timed_out or outcome.exit_code:
            result.error = "Pi timed out" if outcome.timed_out else f"Pi exited {outcome.exit_code}"
    elif group == "B0":
        max_tokens = B0_MAX_OUTPUT
        if task.type == "U2" or synthdocs:
            max_tokens = user_b0_output(window)
            scan = scan_sources(workdir, prompt, limit=window - max_tokens)
            result.meta.update(skipped_files=scan.skipped_files, estimated_prompt_tokens=scan.prompt_tokens)
            content = scan.content
            if content is None:
                result.error = ("repo exceeds window" if synthdocs else
                                f"B0 whole-repository prompt exceeds the {window:,}-token big window "
                                f"({scan.prompt_tokens:,} estimated input + {max_tokens:,} reserved output)")
                return
        else:
            blocks = [
                f"### {p.relative_to(workdir).as_posix()}\n{p.read_text(encoding='utf-8')}"
                for p in _b0_paths(task, workdir)
            ]
            content = "\n\n".join([*blocks, prompt])
            if tokens.estimate(content) + max_tokens > window:
                result.error = "repo exceeds window"
                return
        reply = ctx.llm.chat([{"role": "user", "content": content}],
                             run_id=run_id, window=window, max_tokens=max_tokens)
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
            result.meta["techniques"] = asdict(run_techniques(ctx.techniques, group, task, regions))
            caps = None
            if synthdocs or selection["sweep"] == "on" or regions > config.SWEEP_MIN_REGIONS:
                calls, usd = config.Budget().c_task_caps(regions)
                caps = calls, usd
                result.meta.update(max_llm_calls=calls, max_cost_usd=usd)
            ctx.ledger.set_run_caps(run_id, caps)

        edit_meta = {"baseline_failures": task.meta["baseline_failures"]} if task.type == "R4" else {}
        public_task = replace(task, prompt=prompt, meta=edit_meta, hidden_tests={}, answer=None)
        options = ({"standalone": True, "on_event": on_event, "run_check": run_check}
                   if task.type in {"U1", "U2"} else {})
        if recorder is not None:
            options["recorder"] = recorder
        if ctx.techniques != Techniques():
            options["techniques"] = ctx.techniques
        if selection["protocol"] == "v2":
            options.update(protocol="v2", state_dir=ctx.exp_dir)
        if selection["index"] == "knowledge":
            from ases.core.index_cache import load_or_build

            options["index"] = load_or_build(workdir, ctx.exp_dir, run_id=run_id, window=window,
                                             profile="knowledge")
        outcome = solve(public_task, workdir, llm=ctx.llm, pi=ctx.pi, run_id=run_id, window=window,
                        multi_agent=group == "C", on_region_count=set_run_caps, **options)
        result.answer_text = outcome.answer_text
        result.meta.update(outcome.meta)
        result.error = str(outcome.meta.get("error", ""))


def run_one(group: str, task: Task, ctx: RunContext, *, rep: int = 0) -> RunResult | None:
    """Run and grade one condition, skipping QA-only groups for edit tasks."""
    run_id = _run_id(group, task, rep)
    if group in QA_ONLY_GROUPS and task.type not in QA_TYPES:
        return None
    workdir = ctx.exp_dir / "work" / run_id
    docker = isinstance(ctx.pi, PiRunner) and (group in {"A", "B"} or (group == "C" and task.type not in QA_TYPES))
    remove_workdir = cleanup if docker else shutil.rmtree
    started = time.monotonic()
    # Ledger entries of earlier attempts (same run_id, e.g. an infra re-run) are not this run's.
    attempt = time.time()
    ctx.ledger.set_attempt_start(run_id, attempt)
    row = RunResult(task.id, group, run_id, False, meta=_run_metadata(ctx, group, task))
    recorder = None
    if ctx.record_handoffs:
        row.meta["attempt_start"] = attempt
        if group in {"C", "C1"}:
            recorder = HandoffRecorder(ctx.exp_dir / "handoffs" / f"{run_id}.jsonl", run_id)
    try:
        # A previous interruption can leave a partially edited worktree.
        if workdir.is_symlink():
            raise ValueError("Run directory is a symlink")
        if workdir.exists():
            remove_workdir(workdir)
        prepare_workdir(task, workdir)
        run_agent(ctx, task, workdir, row, recorder=recorder)
        if not row.error:
            if group == "R" and task.type == "U2":
                row.success = None
            else:
                row.success, detail = grade(task, row.answer_text, workdir)
                row.meta["grade_detail"] = detail[-500:]
    except Exception as exc:
        row.error = repr(exc)[:500]
    finally:
        if not ctx.keep_workdirs and workdir.is_dir() and not workdir.is_symlink():
            try:
                remove_workdir(workdir)
            except OSError as exc:
                # Preserve a completed grading decision even if the checkout needs manual cleanup.
                row.meta["cleanup_error"] = repr(exc)[:500]
                _LOG.warning("Could not clean run directory %s", workdir)

    # All helper calls are charged to the parent task.
    summary = ctx.ledger.summary(run_id, family=True, since=attempt)
    row.n_calls = summary["n_calls"]
    row.cost_usd = summary["cost_usd"]
    row.max_prompt_tokens = summary["max_prompt_tokens"]
    row.rejected_calls = summary["rejected"]
    entries = ctx.ledger.entries(run_id, family=True, since=attempt)
    row.meta["accepted_max_prompt_tokens"] = max(
        (entry.get("prompt_tokens", 0) for entry in entries
         if not entry.get("rejected") and 200 <= entry.get("status", 200) < 300), default=0)
    infra = infra_error(entries)
    if infra and not row.success:
        # Not an agent failure: excluded from the statistics and re-run on resume.
        row.error = infra
    row.meta["max_delivered_tokens"] = summary["max_delivered_tokens"]
    row.meta["unmetered_calls"] = summary["unmetered"]
    row.meta["prompt_tokens_total"] = summary["prompt_tokens"]
    row.meta["completion_tokens_total"] = summary["completion_tokens"]
    row.meta["cache_hit_total"] = summary["cache_hit"]
    if ctx.git_commit:
        row.meta["git_commit"] = ctx.git_commit
    if group in {"C", "C1", "R"}:
        limits = config.Budget()
        if (row.cost_usd > row.meta.get("max_cost_usd", limits.per_c_run_usd)
                or row.n_calls > row.meta.get("max_llm_calls", limits.per_c_run_calls)
                or any(entry.get("budget_exhausted") for entry in entries)):
            row.success = False
            row.error = "budget exhausted"
    row.secs = time.monotonic() - started
    return row


def _completed(stream: BinaryIO, selection: Techniques = Techniques(), tasks: Mapping[str, Task] | None = None,
               groups: Collection[str] = ()) -> set[str]:
    """Recover an interrupted final append, preserving all complete records."""
    stream.seek(0)
    ids = set()
    for line in stream:
        if not line.strip():
            continue
        try:
            record = json.loads(line)
            group = record.get("group")
            task = tasks.get(record["task_id"]) if tasks is not None and group in groups else None
            if task is not None:
                meta = record.get("meta", {})
                regions = meta.get("regions", 0)
                current = run_techniques(selection, group, task, regions)
                version = meta.get("protocol", "v1")
                if group in CORE_GROUPS:
                    previous = meta.get("techniques")
                    if previous is None:
                        index = meta.get("index_profile", "knowledge" if task.type in SYNTHDOCS_TYPES else "code")
                        previous = asdict(run_techniques(Techniques(index=index, protocol=version), group, task, regions))
                    if previous != asdict(current):
                        raise ValueError("Cannot resume results with different techniques")
                elif version != ("v1" if selection.protocol == "auto" else selection.protocol):
                    raise ValueError("Cannot resume results with a different protocol")
            if not str(record.get("error", "")).startswith("infra:"):
                ids.add(record["run_id"])
        except (json.JSONDecodeError, UnicodeDecodeError):
            if line.endswith(b"\n"):
                raise
            stream.truncate(stream.tell() - len(line))
            break
        if not line.endswith(b"\n"):
            stream.write(b"\n")
    return ids


def run_many(groups: list[str], tasks: list[Task], ctx: RunContext, *, reps: int = 1,
             concurrency: int = 2, budget_usd: float = 10.0, results_path: Path,
             keep_workdirs: bool | None = None) -> list[RunResult]:
    """Append new results as they finish and return the rows produced by this call."""
    if concurrency < 1 or reps < 1 or budget_usd < 0:
        raise ValueError("Expected positive reps and concurrency and nonnegative budget")
    if keep_workdirs is not None:
        ctx = replace(ctx, keep_workdirs=keep_workdirs)
    if "R" in groups and ctx.cancelled is None:
        ctx = replace(ctx, cancelled=threading.Event())
    jobs = product(range(reps), tasks, groups)
    results_path.parent.mkdir(parents=True, exist_ok=True)
    rows: list[RunResult] = []
    lock = threading.Lock()
    for task in tasks:
        for group in groups:
            run_techniques(ctx.techniques, group, task)
    with results_path.open("a+b") as stream:
        # One coordinator per results file, including concurrent invocations of the CLI.
        fcntl.flock(stream, fcntl.LOCK_EX)
        claimed = _completed(stream, ctx.techniques, {task.id: task for task in tasks}, groups)

        def execute(group: str, task: Task, rep: int) -> None:
            if ctx.cancelled is not None and ctx.cancelled.is_set():
                return
            if ctx.ledger.total_cost() >= budget_usd:
                _LOG.warning("Experiment budget exhausted before %s-%s-r%s", group, task.id, rep)
                return
            row = run_one(group, task, ctx, rep=rep)
            if row is not None and not (group == "R" and row.error == "RLM cancelled"):
                encoded = (json.dumps(asdict(row), ensure_ascii=False) + "\n").encode("utf-8")
                with lock:
                    stream.write(encoded)
                    stream.flush()
                    rows.append(row)

        with ThreadPoolExecutor(max_workers=concurrency) as pool:
            pending = set()
            try:
                for rep, task, group in jobs:
                    if ctx.cancelled is not None and ctx.cancelled.is_set():
                        break
                    run_id = _run_id(group, task, rep)
                    if run_id in claimed or (group in QA_ONLY_GROUPS and task.type not in QA_TYPES):
                        continue
                    if ctx.ledger.total_cost() >= budget_usd:
                        _LOG.warning("Experiment budget exhausted; stopping scheduling")
                        break
                    pending.add(pool.submit(execute, group, task, rep))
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
