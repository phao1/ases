"""Matched estimates for company experiments. The independent unit is a task."""

from __future__ import annotations

from collections import defaultdict
from functools import lru_cache
from statistics import fmean, median

from ases.bench.report import DEFAULT_EPSILON, MIN_PAIRS, bootstrap_interval
from ases.core.handoff import HANDOFF_COUNTERS
from ases.core.source_metrics import aggregate_metrics, numeric_metrics
from ases.eval_ablation import _number, _task
from ases.eval_bundle import VERSION
from ases.eval_catalog import _NO_DATE, _date
from ases.eval_experiments import LARGE, SMALL
from ases.eval_holdout import DEMO, DEMO_NOTE, platform_suite
from ases.eval_observability import _flag, attempt_id
from ases.eval_trace import OPENING_COUNTERS, STARTUP_CODES

_MIN_FORMAL_TASKS = 30
_RESAMPLES = 2_000
_SEED = 20261202
_GRADED_STATUSES = ("done", "completed", "success", "passed", "graded")


def graded_result(attempt: dict) -> bool | None:
    """A failed attempt (including no patch) scores zero. Infrastructure errors do not."""
    status = attempt.get("status")
    if status == "failed":
        return False
    if status is not None and status not in _GRADED_STATUSES:
        return None
    value = attempt.get("resolved")
    if type(value) in (bool, int) and value in (0, 1):
        return bool(value)
    return None


def _first(row: dict, *keys: str) -> float | None:
    return next((value for key in keys if (value := _number(row.get(key))) is not None), None)


def _token_total(row: dict) -> int | float | None:
    """Some platform versions return decimal strings or a zero alongside the populated field."""
    for key in ("tokens_total", "total_tokens", "tokens"):
        value = row.get(key)
        if isinstance(value, str) and value.isascii() and value.isdigit() and len(value) <= 19:
            value = int(value)
        if _number(value):
            return value
    return None


def _resources(attempt: dict, trace: dict) -> dict:
    """Keep sources separate so both members of a pair use comparable units."""
    start, end = _date(attempt.get("started_at")), _date(attempt.get("finished_at"))
    seconds = (end - start).total_seconds() if _NO_DATE < start <= end else None
    if seconds is None:
        seconds = _first(attempt, "duration_seconds", "elapsed_seconds", "seconds")
        if seconds is None and (ms := _number(attempt.get("duration_ms"))) is not None:
            seconds = ms / 1000
    incoming, outgoing = _number(trace.get("input_tokens")), _number(trace.get("output_tokens"))
    trace_tokens = None
    if incoming is not None and outgoing is not None:
        trace_tokens = (incoming + outgoing + (_number(trace.get("cached_tokens")) or 0)
                        + (_number(trace.get("cache_write_tokens")) or 0))
    return {"usd": _first(attempt, "cost_usd", "total_cost_usd"),
            "tokens": _first(attempt, "tokens_total", "total_tokens", "tokens"),
            "trace_tokens": trace_tokens, "seconds": seconds, "trace_seconds": _number(trace.get("seconds"))}


def trace_tool_calls(trace: dict) -> int | None:
    counts = trace.get("tools")
    if not isinstance(counts, dict) or any(type(n) is not int or _number(n) is None for n in counts.values()):
        return None
    return sum(counts.values())


def execution_evidence(trace: dict) -> dict:
    """Only fixed fields and counters can enter the portable execution report."""
    result = {"patch": trace.get("patch"), "failed": trace.get("failed")}
    if isinstance(code := trace.get("startup_code"), str) and code in STARTUP_CODES:
        result["startup_code"] = code
    for key in ("duration_ms", "duration_api_ms"):
        if (value := _number(trace.get(key))) is not None:
            result[key] = value
    if isinstance(ases := trace.get("ases"), dict):
        result["ases"] = {key: ases[key] for key in (
            "opencode", "opencode_version", "opencode_status", "opencode_steps", "requested_window", "window",
            "max_delivered_tokens", "unmetered", "rejected", "timed_out", "time_limit_s", "simulated") if key in ases}
        if type(limit := ases.get("scout_timeout_s")) is int and 0 < limit < 100_000:
            result["ases"]["scout_timeout_s"] = limit
        calls = ases.get("calls", {})
        result["ases"].update({k: ases[k] for k in (*OPENING_COUNTERS, *HANDOFF_COUNTERS)
                               if type(ases.get(k)) is int and ases[k] >= 0})
        result["ases"].update(numeric_metrics(ases))
        result["ases"]["calls"] = {role: calls[role] for role in ("opencode", "main", "expert", "consult")
                                   if isinstance(calls, dict) and type(calls.get(role)) is int}
    return result


def _window_issues(trace: dict, arm: dict, version: str) -> list[str]:
    """Name failed checks without exposing any unexpected platform values."""
    record = trace.get("ases")
    window = arm.get("window")
    if not isinstance(record, dict):
        return ["ases"]
    expected = {"window": window, "requested_window": window, "unmetered": 0,
                "abilities": arm.get("abilities"), "opencode": arm.get("opencode")}
    issues = []
    if record.get("simulated"):
        issues.append("simulated")
    if window not in (SMALL, LARGE):
        return ["window"]
    if not 0 < (_number(record.get("max_delivered_tokens")) or 0) <= window:
        issues.append("max_delivered_tokens")
    if arm.get("opencode") in ("scout", "native"):
        expected.update(opencode_status="succeeded", opencode_version=version)
        calls = record["calls"] if isinstance(record.get("calls"), dict) else {}
        if not _number(calls.get("opencode")):
            issues.append("calls.opencode")
        if not _number(record.get("opencode_steps")):
            issues.append("opencode_steps")
        main = _number(calls.get("main"))
        if main is None or bool(main) != (arm["opencode"] == "scout"):
            issues.append("calls.main")
    return issues + [k for k, v in expected.items() if record.get(k) != v or type(record.get(k)) is not type(v)]


def _window_ok(trace: dict, arm: dict, version: str) -> bool:
    return not _window_issues(trace, arm, version)


def matching_attempts(plan: dict, arm: dict) -> dict[tuple[str, int], tuple[dict, dict]]:
    """Find unique, current, in-scope attempts for reporting and failure diagnosis."""
    attempts = {}
    duplicates = set()
    tasks = set(plan.get("tasks", []))
    for row in arm["rounds"]:
        if row.get("runner_fault") or row.get("events_error"):
            continue
        rep, run = row.get("repeat_index", row["rep"]), row.get("run", {})
        if plan.get("repeats") and rep not in plan["repeats"]:
            continue
        model = run.get("model")
        if isinstance(model, dict):
            model = model.get("id")
        if model and plan.get("model") and model != plan["model"]:
            continue
        suite = run.get("eval_set")
        if isinstance(suite, dict):
            suite = suite.get("slug")
        if suite and plan.get("eval_set") and suite != platform_suite(plan["eval_set"]):
            continue
        version = row.get("version", arm.get("version"))
        if run.get("version_label") and version and run["version_label"] != version:
            continue
        if run.get("repeat_index") is not None and run["repeat_index"] != rep:
            continue
        for attempt in row["attempts"]:
            task = _task(attempt)
            if "task" in row and task != row["task"]:
                continue
            if task is None or (tasks and task not in tasks) or _flag(attempt.get("historical")):
                continue
            key = task, rep
            # Multiple current attempts for one cell are ambiguous, even if one passed.
            if key in attempts:
                duplicates.add(key)
            attempts[key] = (row, attempt)
    for key in duplicates:
        del attempts[key]
    return attempts


def execution_failed(attempt: dict, trace: dict) -> bool:
    code = attempt.get("agent_exit")
    return (attempt.get("status") == "error" or trace.get("failed") is True
            or type(code) is int and code != 0)


def attempt_readback(row: dict, aid: str | None) -> dict:
    """Never use a different attempt's read failure to explain a missing trace."""
    matches = [r for r in row.get("reads", []) if aid and r.get("attempt") == aid]
    return matches[0] if len(matches) == 1 else {}


def _observations(plan: dict, index: int, arm: dict, traces: dict) -> dict:
    observations = {}
    for key, (row, attempt) in matching_attempts(plan, arm).items():
        if plan.get("batch") and not row.get("check", {}).get("verified"):
            continue
        passed = graded_result(attempt)
        if passed is None and not (plan.get("key") == "smoke" and attempt.get("status") == "error"):
            continue
        ident = attempt_id(attempt)
        trace = traces.get((row["rep"], ident), {})
        verified = _window_ok(trace, plan["arms"][index], plan.get("opencode_version", VERSION))
        evidence = {"attempt": ident, "evaluation_id": row.get("evaluation_id"),
                    "status": attempt.get("status"), "passed": passed}
        if not plan.get("formal"):
            # Small, numeric counters for comparing the two paths without exporting tool contents.
            record = trace.get("ases") or {}
            counters = ("window", "max_delivered_tokens", "rejected", "regions", "splits", "expert_claims",
                        "retained_claims", "board_claims", "reviewed_claims", "opencode_steps",
                        *OPENING_COUNTERS, *HANDOFF_COUNTERS)
            evidence["diagnostics"] = {"window_ok": verified, "tool_errors": trace.get("errors"),
                                       **numeric_metrics(record),
                                       **{k: record[k] for k in counters if k in record}}
        observations[key] = {
            "evidence": evidence,
            "window_ok": verified,
            "telemetry": trace.get("ases"),
            "ability_calls": trace.get("abilities"),
            **_resources(attempt, trace),
        }
        if plan.get("key") == "smoke":
            # A run total belongs to this attempt only when it was the sole task.
            run = row.get("run", {}) if len(row["attempts"]) == 1 else {}
            cell = observations[key]
            if run.get("task_count", 1) != 1:
                run = {}
            cell["tokens"] = _token_total(attempt) or _token_total(run)
            # ASES records ordinary input separately from cache reads and writes.
            # Never attribute the computed subtotal to the platform.
            incoming, outgoing = _number(trace.get("input_tokens")), _number(trace.get("output_tokens"))
            cell["uncached_tokens"] = (incoming + outgoing if incoming is not None and outgoing is not None
                                       and _number(trace.get("cached_tokens")) is not None else None)
            tools = _first(attempt, "tool_calls", "tool_calls_total", "total_tool_calls")
            platform_tools = tools if tools is not None else _first(run, "tool_calls", "tool_calls_total")
            logged = trace_tool_calls(trace)
            cell["tool_calls"] = platform_tools
            cell["tool_calls_source"] = "platform" if platform_tools is not None else None
            if not platform_tools and logged:
                cell.update(tool_calls=logged, tool_calls_source="trace")
            info = execution_evidence(trace)
            cell["execution_failed"] = execution_failed(attempt, trace)
            code = attempt.get("agent_exit")
            cell["agent_exit"] = code if type(code) is int else None
            cell["step_limit"] = trace.get("stop_code") == "step_limit"
            cell["exit_124"] = type(code) is int and code == 124
            meta = attempt.get("meta")
            cell["platform_timeout"] = cell["execution_failed"] and isinstance(meta, dict) and meta.get("failure") == "timeout"
            cell["sigterm"] = trace.get("sigterm") is True and trace.get("failed") is True
            cell["missing_log"] = not trace and attempt_readback(row, ident).get("code") == "missing_log"
            if cell["execution_failed"] and not trace and platform_tools == 0:
                # The platform can return an unverified zero when no log was collected.
                cell.update(tool_calls=None, tool_calls_source=None)
            cell["startup_code"] = info.get("startup_code")
            cell["duration_ms"] = info.get("duration_ms")
            cell["duration_api_ms"] = info.get("duration_api_ms")
            telemetry = info.get("ases", {})
            cell["scout_timeout_s"] = telemetry.get("scout_timeout_s")
            # Eval can grade a saved patch after the agent stops. Keep the
            # execution warning, but allow descriptive single-task comparisons
            # for a confirmed pass. Never waive infrastructure/timeout failures.
            cell["graded_after_stop"] = (
                passed is True and attempt.get("status") in _GRADED_STATUSES
                and cell["execution_failed"] and cell["agent_exit"] in (None, 0, 1)
                and (cell["step_limit"] or cell["agent_exit"] == 1)
                and not (cell["sigterm"] or cell["startup_code"] or telemetry.get("timed_out")
                         or telemetry.get("opencode_status") == "failed" or attempt.get("error"))
                and (not isinstance(meta, dict) or meta.get("failure") in (None, "", "agent"))
            )
            cell["usage"] = {"input": _number(trace.get("total_input_tokens")),
                             "output": _number(trace.get("output_tokens")),
                             "peak": _number(telemetry.get("max_delivered_tokens")),
                             "calls": telemetry.get("calls", {})}
            if "opening_regions" in telemetry:
                cell["usage"]["opening"] = {k.removeprefix("opening_"): telemetry[k]
                                            for k in OPENING_COUNTERS if k in telemetry}
            cell["start"] = _date(attempt.get("started_at"))
            cell["end"] = _date(attempt.get("finished_at"))
    return observations


def _single_task(plan: dict, observations: list[dict], paired: bool) -> dict:
    """Compare measured attempt intervals, independent of upload, queue and polling time."""
    key = plan["tasks"][0], plan["repeats"][0]
    cells = [arm.get(key) for arm in observations]
    rows = []
    for cell in cells:
        if not cell:
            rows.append(None)
            continue
        row = {"passed": cell["evidence"]["passed"], "window_ok": cell["window_ok"], "usage": cell["usage"],
               "tool_calls": cell["tool_calls"], "tool_calls_source": cell["tool_calls_source"],
               "scout_timeout_s": cell["scout_timeout_s"], "usd": cell["usd"],
               "platform_tokens": cell["tokens"] or None, "trace_tokens": cell["trace_tokens"] or None,
               **{k: cell[k] for k in ("execution_failed", "graded_after_stop", "agent_exit", "step_limit", "uncached_tokens",
                                       "exit_124", "platform_timeout", "sigterm", "missing_log", "startup_code",
                                       "duration_ms", "duration_api_ms")}}
        for metric in ("tokens", "seconds"):
            # Prefer the same source for both values, as in _ratio.
            source = metric
            if paired and not all(c[metric] for c in cells) and all(c["trace_" + metric] for c in cells):
                source = "trace_" + metric
            elif not cell[metric]:
                source = "trace_" + metric
            row[metric] = cell[source] or None
            row[metric + "_source"] = ("platform" if source == metric else "trace") if row[metric] else None
        rows.append(row)
    overlap = span = None
    if paired and all(_NO_DATE < c["start"] < c["end"] for c in cells):
        a, b = cells
        overlap = max(0, (min(a["end"], b["end"]) - max(a["start"], b["start"])).total_seconds())
        span = (max(a["end"], b["end"]) - min(a["start"], b["start"])).total_seconds()
    pair = [(cells[0], cells[1])] if paired else []
    return {"arms": rows, "overlap_seconds": overlap, "span_seconds": span,
            "platform_token_ratio": _ratio(pair, "tokens"), "trace_token_ratio": _ratio(pair, "trace_tokens"),
            "uncached_token_ratio": _ratio(pair, "uncached_tokens")}


def _ratio(cells: list[tuple[dict, dict]], *sources: str) -> float | None:
    """Ratio of totals over the same repeats, requiring complete accounting for each task."""
    numerator = denominator = 0
    for left, right in cells:
        for source in sources:
            a, b = left[source], right[source]
            if a is not None and b is not None and a > 0 and b > 0:
                numerator += a
                denominator += b
                break
        else:
            return None
    return numerator / denominator if denominator else None


def _diagnostics(observations: dict, pairs: list[dict]) -> dict:
    """Intermediate counts from the same pairs, never oracle-based success measurements."""
    results = {}
    for name, part, total in (("handoff", "retained_claims", "expert_claims"),
                              ("evidence", "reviewed_claims", "board_claims")):
        numerator = denominator = attempts = 0
        for pair in pairs:
            record = observations[pair["task"], pair["rep"]]["telemetry"]
            if not isinstance(record, dict):
                continue
            n, d = record.get(part), record.get(total)
            if type(n) is int and type(d) is int and 0 <= n <= d:
                numerator += n
                denominator += d
                attempts += 1
        results[name] = {"numerator": numerator, "denominator": denominator, "attempts": attempts,
                         "rate": numerator / denominator if denominator else None}
    results["source_metrics"] = aggregate_metrics(
        observations[pair["task"], pair["rep"]]["telemetry"] or {} for pair in pairs)
    return results


@lru_cache(maxsize=64)
def _interval(deltas: tuple[float, ...]) -> tuple[float, float] | None:
    # Resampling an all-tie or constant series would give a misleading zero-width interval.
    if len(deltas) < MIN_PAIRS or sum(d != 0 for d in deltas) < 6 or len(set(deltas)) == 1:
        return None
    return bootstrap_interval([deltas], seed=_SEED, n_boot=_RESAMPLES)


def _decision(plan: dict, row: dict, statuses: set[str]) -> tuple[str, str]:
    if row["simulated"]:
        return "simulated", "模拟平台只用于验证流程，分数和轨迹均为演示数据。"
    if not statuses <= {"done", "partial", "failed", "aborted"}:
        return "pending", "等待两组运行结束。"
    if statuses != {"done"}:
        return "incomplete", "存在中止、未完成或失败的运行，仅展示已取得的配对结果。"
    if row["pairs"] != row["expected_pairs"] or not row["pairs"]:
        return "incomplete", "存在缺失、执行错误、重复或配置不符的记录，仅统计同题同轮有效配对。"
    if row["key"] != "north":
        if row["window_checked"] != row["window_expected"]:
            return "unverified", "能力组合、OpenCode 模式或窗口尚未完成逐题核验。"
        if len(row.get("disabled", [])) > 1:
            return "exploratory", "多项能力一起关闭，差值不能归因于其中一项。"
        if row.get("ability") and not row["activated_pairs"]:
            if row["ability"] in ("experts", "consult", "recursive"):
                return "exploratory", "配对记录中没有观察到该能力触发，当前差值无法说明使用它的收益。"
            return "exploratory", "没有记录到显式工具调用。该开关也可能通过索引或提示内容影响结果。"
        return "exploratory", "消融差值用于定位改进方向，多项对比未做多重检验校正。"
    if plan.get("eval_set") == DEMO:
        return "pilot", DEMO_NOTE
    if not plan.get("formal"):
        return "pilot", "本轮用于开发验证，正式结论需在独立评测集上复测。"
    if row["tasks"] < _MIN_FORMAL_TASKS:
        return "pilot", f"成对题目少于 {_MIN_FORMAL_TASKS} 道，重复运行不增加独立样本数。"
    if row["window_checked"] != row["window_expected"] or not row["window_checked"]:
        return "unverified", "运行记录缺少窗口证据，或窗口、能力、OpenCode 模式与计划不一致。"
    if not row["baseline_verified"]:
        return "unverified", "需确认对照组运行原生 OpenCode 且窗口为 1M。"
    if row["ci"] is None:
        return "unclear", "差值缺少变化或有差异的题不足 6 道，无法给出可靠区间。"
    lo, hi = row["ci"]
    if hi < -DEFAULT_EPSILON:
        return "inferior", "95% 区间上限低于 −3 个百分点。"
    if row["cost_tasks"] != row["tasks"]:
        return "incomplete", "缺少逐题费用，无法核对 3 倍费用上限。"
    if row["cost_basis"] != "usd":
        quality = "通过率区间支持提升" if lo > 0 else "通过率达到非劣线" if lo >= -DEFAULT_EPSILON else "通过率尚无定论"
        return "cost_unknown", f"{quality}。只有 token 用量，无法核对费用上限。"
    if row["cost_ratio"] > 3:
        return "over_budget", "逐题费用倍数的中位数超过 3 倍。"
    if lo < -DEFAULT_EPSILON:
        return "unclear", "95% 区间跨过 −3 个百分点，当前样本不能确定是否不劣。"
    if lo > 0:
        return "superior", "95% 区间下限大于 0，逐题费用倍数的中位数在 3 倍以内。"
    return "non_inferior", "95% 区间下限达到 −3 个百分点，逐题费用倍数的中位数在 3 倍以内。"


def _comparison(plan: dict, comparison: dict, observations: list[dict], arms: list[dict]) -> dict:
    left, right = comparison["left"], comparison["right"]
    repeats = plan["repeats"]
    pairs = []
    left_rates, right_rates, deltas = [], [], []
    wins, losses = [], []
    ratios = defaultdict(list)
    checked_left = checked_right = 0
    traced = activated = 0
    for task in plan["tasks"]:
        cells = []
        for rep in repeats:
            a = observations[left].get((task, rep))
            b = observations[right].get((task, rep))
            if not a or not b or any(c.get("execution_failed") and not c.get("graded_after_stop") for c in (a, b)):
                continue
            if any(c.get("graded_after_stop") for c in (a, b)) and any(
                    c["evidence"]["status"] not in _GRADED_STATUSES for c in (a, b)):
                continue
            evaluation = a["evidence"]["evaluation_id"]
            if evaluation is not None and evaluation == b["evidence"]["evaluation_id"]:
                continue
            cells.append((a, b))
            checked_left += a["window_ok"]
            checked_right += b["window_ok"]
            calls = a["ability_calls"]
            if comparison.get("ability") and isinstance(calls, dict):
                traced += 1
                switches = comparison.get("disabled", [comparison["ability"]])
                activated += int(any(_number(calls.get(name)) for name in switches))
            pairs.append({"task": task, "rep": rep, "left": a["evidence"], "right": b["evidence"]})
        if not cells:
            continue
        left_rates.append(fmean(a["evidence"]["passed"] for a, _ in cells))
        right_rates.append(fmean(b["evidence"]["passed"] for _, b in cells))
        delta = left_rates[-1] - right_rates[-1]
        deltas.append(delta)
        if delta > 0:
            wins.append(task)
        elif delta < 0:
            losses.append(task)
        for sources in (("usd",), ("tokens", "trace_tokens"), ("seconds", "trace_seconds")):
            if (ratio := _ratio(cells, *sources)) is not None:
                ratios[sources[0]].append(ratio)
    cost_basis = "usd" if len(ratios["usd"]) >= len(ratios["tokens"]) else "tokens"
    costs = ratios[cost_basis]
    expected = len(plan["tasks"]) * len(repeats)
    candidate, baseline = plan["arms"][left], plan["arms"][right]
    capacity = _number(plan.get("capacity"))
    verified = (plan.get("baseline_verified") is True and (capacity is None or capacity >= LARGE)
                and baseline.get("window") == LARGE
                and baseline.get("opencode") == "native" and baseline.get("abilities") == []
                and candidate.get("opencode") == "scout" and candidate.get("window") == SMALL
                and checked_right == expected and expected > 0)
    interval = _interval(tuple(sorted(deltas)))
    row = {**comparison, "paired": pairs, "pairs": len(pairs), "expected_pairs": expected,
           "tasks": len(deltas), "expected_tasks": len(plan["tasks"]),
           "left_rate": fmean(left_rates) if deltas else None, "right_rate": fmean(right_rates) if deltas else None,
           "delta": fmean(deltas) if deltas else None, "ci": list(interval) if interval else None,
           "wins": len(wins), "losses": len(losses), "ties": len(deltas) - len(wins) - len(losses),
           "win_tasks": wins, "loss_tasks": losses,
           "traced_pairs": traced, "activated_pairs": activated,
           "cost_basis": cost_basis if costs else None, "cost_tasks": len(costs),
           "cost_ratio": median(costs) if costs else None, "token_tasks": len(ratios["tokens"]),
           "token_ratio": median(ratios["tokens"]) if ratios["tokens"] else None,
           "time_tasks": len(ratios["seconds"]), "time_ratio": median(ratios["seconds"]) if ratios["seconds"] else None,
           "window_checked": checked_left + checked_right, "window_expected": 2 * expected,
           "capacity_source": ("gateway" if capacity is not None else "operator" if plan.get("baseline_verified") else None),
           "left_diagnostics": _diagnostics(observations[left], pairs),
           "right_diagnostics": _diagnostics(observations[right], pairs),
           "baseline_verified": verified}
    row["simulated"] = (any(r.get("run", {}).get("simulated") or any(a.get("simulated") for a in r["attempts"])
                            for i in (left, right) for r in arms[i]["rounds"])
                        or any((entry.get("telemetry") or {}).get("simulated")
                               for i in (left, right) for entry in observations[i].values()))
    row["verdict"], row["reason"] = _decision(plan, row, {arms[left]["status"], arms[right]["status"]})
    return row


def _scorecard(plan: dict, comparisons: list[dict]) -> list[dict]:
    north = next((row for row in comparisons if row["key"] == "north"), None)
    difference = None
    if north and north["delta"] is not None and plan.get("eval_set") != DEMO:
        difference = f'{north["delta"] * 100:+.2f} 个百分点'
    # For cumulative ablations the last left arm has the full set of selected abilities.
    active = north or comparisons[-1]
    name = plan["arms"][active["left"]].get("name", "实验组")
    resources = []
    if north or len(comparisons) == 1:
        if active["cost_ratio"] is not None:
            unit = "Token 用量" if active["cost_basis"] == "tokens" else "费用"
            resources.append(f'{unit} {active["cost_ratio"]:.2f}×（{active["cost_tasks"]} 题）')
        if active["time_ratio"] is not None:
            resources.append(f'耗时 {active["time_ratio"]:.2f}×（{active["time_tasks"]} 题）')
        resource_note = ("逐题计算同轮合计之比，再取中位数。Token 用量仅作费用估算。"
                         if resources else "需要两组同题同轮的逐题费用、token 或用时。")
    else:
        resource_note = "逐项消融使用不同对照组，分别计算每一步的倍数。"

    def note(key: str, description: str) -> str:
        sample = active["left_diagnostics"][key]
        if sample["rate"] is None:
            return ""
        return f'过程诊断中，{name}的{description}为 {sample["numerator"]}/{sample["denominator"]}。'

    return [
        {"key": "north", "title": "等效能力差", "value": difference,
         "reason": north["reason"] if north else "本轮未配置原生 OpenCode 大窗口对照。"},
        {"key": "amplification", "title": "上下文放大倍数", "value": None,
         "reason": "需要不同知识规模下的成功率曲线和实际知识量，窗口大小之比无法衡量放大倍数。"},
        {"key": "audit", "title": "找全率和误报率", "value": None,
         "reason": "需要审计题的标准答案项、报告项与命中项。"},
        {"key": "handoff", "title": "交接保真率", "value": None,
         "reason": note("handoff", "专家陈述在最终上下文中的保留比例") + "正式测量需要比对专家读到和主编排收到的关键事实。"},
        {"key": "evidence", "title": "证据核实率", "value": None,
         "reason": note("evidence", "黑板条目中已核实或驳回的比例") + "正式测量需要逐条答案项与原文核实记录。"},
        {"key": "resources", "title": "费用和耗时倍数", "value": " · ".join(resources) or None,
         "reason": resource_note},
    ]


def _quick_check(plan: dict, arm: dict, traces: dict) -> dict:
    """A wrong answer can still prove the pipeline works. A zero-patch failure cannot."""
    row = arm["rounds"][0]
    if plan.get("batch"):
        return dict(row["check"])
    current = matching_attempts(plan, arm).get((plan["tasks"][0], 1))
    attempt = current[1] if current else {}
    trace = traces.get((1, attempt_id(attempt)), {})
    return execution_check({**row, "status": arm["status"]}, attempt, trace, plan["arms"][0], plan["opencode_version"])


def execution_check(row: dict, attempt: dict, trace: dict, config: dict, version: str) -> dict:
    """Verify one execution independently of whether its answer was correct."""
    simulated = bool(row.get("run", {}).get("simulated") or any(a.get("simulated") for a in row["attempts"]))
    ases = trace.get("ases") or {}
    simulated = simulated or bool(ases.get("simulated"))
    read = attempt_readback(row, attempt_id(attempt))
    score = graded_result(attempt) if attempt.get("status") != "failed" else None
    issues = _window_issues(trace, config, version)
    window_ok = not issues
    submitted = bool(row.get("evaluation_id"))
    timed_out = ases.get("timed_out") is True
    agent_ok = (window_ok and not timed_out and trace.get("failed") is False and
                attempt.get("agent_exit") in (0, None) and
                ("time_limit_s" not in config or ases.get("time_limit_s") == config["time_limit_s"]))
    complete = (submitted and row["status"] == "done"
                and not row.get("runner_fault") and not row.get("events_error") and not simulated and agent_ok
                and score is not None and trace.get("patch") == "nonempty")
    return {"submitted": submitted, "simulated": simulated, "trace": bool(trace), "window_ok": window_ok,
            "preflight_blocked": bool(row.get("delivery", {}).get("blocked")),
            "runner_fault": row.get("runner_fault") or "", "window_issues": issues if trace else [],
            "agent_ok": agent_ok, "timed_out": timed_out, "patch": trace.get("patch", read.get("patch")), "passed": score,
            "graded": score is not None, "verified": complete}


def experiment_metrics(plan: dict, arms: list[dict], traces: dict[str, dict[tuple[int, str], dict]]) -> dict:
    if plan.get("key") == "quick":
        check = _quick_check(plan, arms[0], traces.get(arms[0]["id"], {}))
        return {"check": check, "comparisons": [], "metrics": [], "method": {"unit": "pipeline_check"}}
    observations = [_observations(plan, i, arm, traces.get(arm["id"], {})) for i, arm in enumerate(arms)]
    comparisons = [_comparison(plan, spec, observations, arms) for spec in plan["comparisons"]]
    if plan.get("key") == "smoke":
        comparison = comparisons[0]
        single = comparison["single_task"] = _single_task(plan, observations, bool(comparison["pairs"]))
        if comparison["pairs"] and any(cell["graded_after_stop"] for cell in single["arms"]):
            comparison["reason"] += " 平台判题和程序退出分别记录。倍数按本轮实际用量计算，包含异常退出前的消耗。"
        elif any(cell and cell["execution_failed"] for cell in single["arms"]):
            comparison["reason"] = "有程序执行失败。本次不比较解题能力、Token、费用或耗时倍数。"
    return {"comparisons": comparisons, "metrics": _scorecard(plan, comparisons),
            "method": {"unit": "task", "resamples": _RESAMPLES, "seed": _SEED,
                       "min_tasks": _MIN_FORMAL_TASKS, "confidence": 0.95}}
