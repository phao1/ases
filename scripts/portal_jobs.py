"""Export bounded, public views of finished user comparisons."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from html import escape
from math import isfinite
from pathlib import Path

from ases import config
from ases.core.source_metrics import numeric_metrics
from ases.call_chart import MAX_CALLS, call_series, sample_calls
from ases.compare.engine import TERMINAL_STATES
from ases.compare.privacy import Redactor
from ases.compare.report import CALL_LABELS, OUTCOME_LABELS, add_charts, comparison_takeaway
from ases.compare.spec import GROUPS

from portal_comparison import EXPORT_LIMITS, ExportLimits, artifact, excerpt
from portal_replay import ASES_GROUPS, attempt_entries, replay_calls, sampled_replay

MAX_JOBS = 20
_ABSOLUTE_PATH = re.compile(
    r"""(?<![\w./\\<])(?:file://|[A-Za-z]:[\\/]|\\\\|(?<!:)//+|/(?!/))[^\s<>"'`|]+""", re.I,
)
_LEGACY_TAKEAWAYS = ("C delivered up to ", "C window check: ")


@dataclass(frozen=True)
class LaunchedJob:
    id: str
    source: str
    mode: str
    status: str
    finished_at: float
    small: int
    big: int
    b0_prompt_tokens: int | None
    repo_tokens: int | None
    prompt: str
    takeaway: str
    baseline: dict | None
    ratios: dict
    groups: list[dict]


def _read_object(path: Path, root: Path) -> dict:
    if path.is_symlink() or not path.is_file() or artifact(path, root) is None:
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def _number(value: object, default: int | float | None = 0) -> int | float | None:
    return value if type(value) in (int, float) and value >= 0 and isfinite(value) else default


def _diff_excerpt(diff: str, limit: int) -> tuple[str, bool]:
    encoded = diff.encode("utf-8")
    return encoded[:limit].decode("utf-8", errors="ignore"), len(encoded) > limit


def _job_view(report: dict, job: dict, path: Path, finished_at: float, glossary: dict,
              clean: Callable[[str], str]) -> LaunchedJob:
    redactor = Redactor(None, job_dir=path.parent)
    limits = EXPORT_LIMITS[0]

    def text(value: object, limit: int | None = None) -> str:
        safe = _ABSOLUTE_PATH.sub("[redacted]", redactor.text(clean(value))) if isinstance(value, str) else ""
        return safe if limit is None else excerpt(safe, limit)

    def test_view(test: dict | None) -> dict | None:
        if not test:
            return None
        code = test.get("exit_code")
        return {"exit_code": code if type(code) is int else None, "timed_out": test.get("timed_out") is True,
                "success": test.get("success", code == 0) is True, "output": text(test.get("output"), limits.answer)}

    spec = report["spec"]
    job_id, mode, status = report["id"], spec["mode"], report["status"]
    small, big = int(spec["small_window"]), int(spec["big_window"])
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", job_id) or mode not in {"qa", "edit"} or not 0 < small <= big:
        raise ValueError("Invalid job metadata")
    groups = []
    whole_prompt = None
    for run in report["groups"]:
        group, result = run["group"], run["status"]
        if group not in GROUPS or result not in OUTCOME_LABELS:
            raise ValueError("Invalid comparison group")
        capacity = {"small": small, "big": big}[glossary["groups"][group]["window"]]
        window = int(_number(run.get("window")) or capacity)
        series = [(index, used, state) for index, used, state in run.get("series", ())
                  if type(index) is int and index > 0 and (used is None or type(used) is int and used >= 0)
                  and state in CALL_LABELS]
        info = (job.get("groups") or {}).get(group, {})
        parent = info.get("run_id") or f"{group}-{job_id}-r0"
        start = _number(info.get("started_at")) or 0
        entries = attempt_entries(
            [_ledger_call(entry) for entry in run.get("call_series", ())
             if isinstance(entry, dict) and isinstance(key := entry.get("run_id"), str)
             and (key == parent or key.startswith(parent + "."))], start)
        replay = []
        if entries:
            series = call_series(entries)
            replay = replay_calls(entries, series, group, parent, start)
        sample = sample_calls(series, MAX_CALLS)
        count = max(len(series), int(_number(run.get("call_count"))))
        total_tokens = (sum(used or 0 for _, used, _ in series)
                        if count == len(series) and not any(state == "unmetered" for _, _, state in series)
                        else None)
        if group == "B0":
            whole_prompt = max((entry.get("prompt_tokens", 0) for entry in entries), default=0) or None
        success = run.get("success", {"pass": True, "fail": False}.get(result))
        steps = run.get("trace", []) if group in ASES_GROUPS else []
        trace = [{"step": step["step"], "action": text(step["action"], 48), "detail": text(step.get("detail"), 240)}
                 for step in steps[:limits.steps] if type(step.get("step")) is int]
        diff, truncated = _diff_excerpt(text(run.get("diff")), limits.diff)
        maximum = _number(run.get("max_delivered"), None)
        compliant = run.get("window_compliant")
        groups.append({
            "group": group, "status": result, "window": window,
            "calls": int(_number(run.get("calls"), len(series))),
            "seconds": _number(run.get("seconds")), "usd": _number(run.get("usd")),
            "unmetered": _number(run.get("unmetered")), "max_delivered": maximum,
            "window_compliant": compliant if type(compliant) is bool and maximum is not None else None,
            "call_count": count, "total_tokens": total_tokens,
            "series": sample, "replay": sampled_replay(sample, series, replay), "trace": trace,
            "success": success if type(success) is bool else None,
            "trace_count": _number(run.get("trace_count"), len(steps)),
            "source_metrics": numeric_metrics(run.get("source_metrics", {})) or None,
            "map_tokens": _number(run.get("map_tokens"), None), "test": test_view(run.get("test")),
            "answer": text(run.get("answer"), limits.answer), "error": text(run.get("error"), limits.answer),
            "files_changed_count": len(run.get("files_changed", ())),
            "diff_stat": text(run.get("diff_stat"), 2_000), "diff": diff,
            "diff_truncated": truncated or run.get("diff_truncated") is True,
        })
    if not any(run["group"] == "C" for run in groups):
        raise ValueError("Missing comparison group C")
    takeaway = text(report.get("takeaway"), 2_000)
    if not takeaway or takeaway.startswith(_LEGACY_TAKEAWAYS):
        takeaway = comparison_takeaway(groups, has_tests=bool(spec.get("test_command")))
    ratios = report.get("ratios", {})
    repo = report.get("repo") or {}
    estimated = _number(repo.get("repo_tokens"), None) or _number(job.get("repo_tokens"), None)
    return LaunchedJob(job_id, text(spec.get("source"), 160), mode, status, finished_at, small, big,
                       whole_prompt, estimated, text(spec.get("prompt"), limits.prompt),
                       takeaway, test_view(report.get("baseline")),
                       {key: _number(ratios.get(key), None) for key in ("cost_c_over_b", "seconds_c_over_b")}, groups)


def _ledger_call(entry: dict) -> dict:
    """Keep the few numerical fields the report's recorded calls need for replay."""
    values = {key: entry[key] for key in ("status", "prompt_tokens", "completion_tokens", "cache_hit")
              if type(entry.get(key)) is int and entry[key] >= 0}
    times = {key: entry[key] for key in ("ts", "cost_usd") if _number(entry.get(key), None) is not None}
    flags = {key: entry[key] for key in ("rejected", "pre_rejected", "unmetered") if type(entry.get(key)) is bool}
    return values | times | flags | {"run_id": entry["run_id"]}


def launched_jobs(root: Path, glossary: dict, clean: Callable[[str], str]) -> tuple[LaunchedJob, ...]:
    locations = [(root / "runs", root)]
    if config.RUNS_DIR != config.REPO_ROOT / "runs":
        configured = config.RUNS_DIR.resolve()
        locations.append((configured, configured))
    candidates: dict[Path, tuple[float, Path]] = {}
    for runs, trusted_root in locations:
        for pattern in ("portal-jobs/*/report.json", "compare/*/report.json", "imported/**/report.json"):
            for path in runs.glob(pattern):
                if any(part.startswith(".ases-import-") for part in path.parts):
                    continue
                try:
                    report = artifact(path, trusted_root)
                    if report is None or path.is_symlink() or path.parent.is_symlink() or not report.is_file():
                        continue
                    job = _read_object(path.with_name("job.json"), trusted_root)
                    finished = _number(job.get("finished_at"), report.stat().st_mtime)
                    candidates[report] = finished, trusted_root
                except (OSError, RuntimeError, OverflowError):
                    continue
    jobs: dict[str, LaunchedJob] = {}
    for path, (finished, trusted_root) in sorted(candidates.items(),
                                                 key=lambda item: (item[1][0], item[0]), reverse=True):
        try:
            report = _read_object(path, trusted_root)
            if report.get("status") in TERMINAL_STATES:
                job = _job_view(report, _read_object(path.with_name("job.json"), trusted_root),
                                path, finished, glossary, clean)
                jobs.setdefault(job.id, job)
        except (ValueError, KeyError, TypeError, AttributeError, RuntimeError, OverflowError):
            continue
        if len(jobs) == MAX_JOBS:
            break
    return tuple(jobs.values())


def export_jobs(jobs: tuple[LaunchedJob, ...], limits: ExportLimits, glossary: dict,
                limit: int | None = None) -> list[dict]:
    def test_excerpt(test: dict | None) -> dict | None:
        return (test | {"output": excerpt(test["output"], limits.answer)}) if test is not None else None

    exported = []
    for job in jobs[:limit]:
        groups = []
        for run in job.groups:
            diff, truncated = _diff_excerpt(run["diff"], limits.diff)
            groups.append(run | {
                "answer": excerpt(run["answer"], limits.answer), "error": excerpt(run["error"], limits.answer),
                "test": test_excerpt(run["test"]), "trace": run["trace"][:limits.steps],
                "diff_stat": excerpt(run["diff_stat"], limits.diff), "diff": diff,
                "diff_truncated": truncated or run["diff_truncated"],
            })
        charted = add_charts(groups, job.small, job.big, max_calls=limits.calls)
        for run, original in zip(charted, job.groups, strict=True):
            run["replay"] = sampled_replay(run["series"], original["series"], original["replay"])
            if run["chart"]:
                name = escape(glossary["groups"][run["group"]]["name"])
                run["chart"] = run["chart"].replace(f'aria-label="{run["group"]} ', f'aria-label="{name} ', 1)
        exported.append(vars(job) | {
            "prompt": excerpt(job.prompt, limits.prompt), "baseline": test_excerpt(job.baseline),
            "groups": charted,
        })
    return exported
