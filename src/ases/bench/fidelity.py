"""Measure information flow using completed attempts and their context records."""

from __future__ import annotations

import argparse
import json
import re
import tarfile
from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, replace
from pathlib import Path
from tempfile import TemporaryDirectory

from ases import config
from ases.core.grep import TOOLS_VERSION
from ases.core.handoff import HandoffEvent, read_events
from ases.core.handoff_context import FINAL_CONTEXT
from ases.core.source_metrics import aggregate_metrics
from ases.index import codegraph, partition
from ases.ledger import Ledger
from ases.platform import rmtree

from .fidelity_code import TASK_TYPES, CodeItems, answer_prose, trace_addresses
from .fidelity_pi import PiTranscript, archive_transcripts, directory_transcripts, match_transcript
from .fidelity_sources import core_metrics, pi_metrics, source_cells, source_report
from .report import REVIEW_STATS, review_cells, review_totals, write_markdown
from .schema import SYNTHDOCS_TYPES, RunResult, Task, read_tasks
from .synth.tasks import prepare_workdir

_STAGES = ("s1", "s2", "s3", "s4")
_LOSSES = {
    "never_visible": "没看到",
    "visible_not_surfaced": "看到没认出",
    "handoff_loss": "交接中丢失",
    "retained_not_final": "最后没写进答案",
    "unknown": "阶段未知",
}
_CORE_GROUPS = {"C", "C1", "Cv1", "C1v1"}
_RUN_ID = re.compile(r"[A-Za-z0-9_.-]+")


def classify_loss(visible: bool | None, surfaced: bool | None,
                  retained: bool | None, final: bool) -> str | None:
    if final:
        return None
    if visible is False:
        return "never_visible"
    if visible and surfaced is False:
        return "visible_not_surfaced"
    if surfaced and retained is False:
        return "handoff_loss"
    if retained:
        return "retained_not_final"
    return "unknown"


@dataclass(frozen=True)
class _Stages:
    visible: set[str] | None
    surfaced: set[str] | None
    retained: set[str] | None
    final: set[str]
    extras: set[str]
    false_claims: set[str] | None = None
    unverified: set[str] | None = None


def logged_stages(code: CodeItems, events: list[HandoffEvent], *, protocol: str = "v1") -> _Stages:
    loads = [event for event in events if event.kind == "load"]
    visible = {item.item for item in code.truth if any(code.loaded(item, event.addresses) for event in loads)}
    surfaced: set[str] = set()
    false_claims: set[str] = set()
    expert_claimed: dict[str, float] = {}
    retained: set[str] | None = None
    final: set[str] = set()
    extras: set[str] = set()
    for event in events:
        if event.kind == "answer":
            final, extras = code.logged_final(event.claims)
        elif event.kind == "claim":
            candidates = [claim for claim in event.claims if claim.polarity != "negative"]
            if event.dst == "board":
                candidates = [replace(claim, verdict="candidate") for claim in candidates
                              if claim.verdict == "proposed"]
            names, others = code.claims(candidates)
            if protocol == "v2" and code.kind == "T2":
                names.update(item.item for item in code.truth
                             if any(code.loaded(item, claim.evidence) for claim in candidates))
            if event.dst == FINAL_CONTEXT:
                retained = names
            elif event.src != "sweep":
                surfaced.update(names)
                false_claims.update(others)
                if event.src.startswith("expert:"):
                    asserted, asserted_extra = code.claims(claim for claim in candidates
                                                           if claim.verdict != "dependency")
                    if protocol == "v2" and event.dst == "board":
                        asserted.update(names)
                    for name in asserted | asserted_extra:
                        expert_claimed[name] = min(event.ts, expert_claimed.get(name, event.ts))
    unverified = set()
    for name in (final | extras) & expert_claimed.keys():
        unit = code.unit(name)
        if unit is None or not any(event.ts > expert_claimed[name] and code.loaded(unit, event.addresses)
                                   for event in loads):
            unverified.add(name)
    if retained is None and not any(event.kind == "answer" for event in events):
        retained = set()  # An unfinished run produced no final context.
    return _Stages(visible, surfaced, retained, final, extras, false_claims, unverified)


def _post_hoc(code: CodeItems, row: RunResult, graph: codegraph.CodeGraph, window: int) -> _Stages:
    final, extras = code.final(row.answer_text)
    trace = row.meta.get("trace")
    version = row.meta.get("tools_version")
    visible = None
    if isinstance(trace, list):
        synthdocs = code.kind in SYNTHDOCS_TYPES
        if row.meta.get("techniques", {}).get("split") in partition.CONTROL_MODES and any(
                event.get("action") in {"ask_region", "sweep"} for event in trace):
            # No logged handoff. The historical static-directory estimator would
            # assign these region IDs to different files, overstating coverage.
            return _Stages(None, None, None, final, extras)
        if synthdocs:
            trace = [event for event in trace if version == TOOLS_VERSION and event.get("action") == "grep"]
        if trace or not synthdocs:
            knowledge = row.meta.get("techniques", {}).get("index", row.meta.get("index_profile")) == "knowledge"
            addresses = trace_addresses(trace, graph, window, tools_version=version,
                                        all_sources=knowledge or synthdocs, skip_logs=knowledge)
            visible = {item.item for item in code.truth if code.loaded(item, addresses)}
    return _Stages(visible, None, None, final, extras)


def _whole_prompt(code: CodeItems, row: RunResult) -> _Stages:
    final, extras = code.final(row.answer_text)
    surfaced, false_claims = code.prose(answer_prose(row.answer_text))
    surfaced.update(final)
    false_claims.update(extras)
    delivered = row.error != "repo exceeds window"
    visible = set(code.by_name) if delivered else set()
    return _Stages(visible, surfaced, surfaced, final, extras, false_claims, set())


def _pi_stages(code: CodeItems, row: RunResult, transcript: PiTranscript | None) -> _Stages:
    final, extras = code.final(row.answer_text)
    if transcript is None:
        return _Stages(None, None, None, final, extras, unverified=set())
    visible = {item.item for item in code.truth if code.loaded(item, transcript.addresses)}
    surfaced, false_claims = set(), set()
    for message in transcript.assistant:
        names, others = code.prose(answer_prose(message))
        listed, listed_extras = code.final(message)
        surfaced.update(names | listed)
        false_claims.update(others | listed_extras)
    return _Stages(visible, surfaced, None, final, extras, false_claims, set())


def _items_report(code: CodeItems, stages: _Stages) -> list[dict]:
    records = []
    for item in code.truth:
        visible, surfaced, retained = (None if names is None else item.item in names
                                       for names in (stages.visible, stages.surfaced, stages.retained))
        final = item.item in stages.final
        records.append({
            "item": item.item,
            "addresses": [str(address) for address in item.addresses],
            "primary": str(item.primary),
            "s1": visible, "s2": surfaced, "s3": retained, "s4": final,
            "loss": classify_loss(visible, surfaced, retained, final),
        })
    return records


def _ids(values: set[str] | None) -> list[str] | None:
    return None if values is None else sorted(values)


def _run_report(row: RunResult, code: CodeItems, stages: _Stages, mode: str, metrics: dict | None = None) -> dict:
    if code.kind in {"T2", "T8"} and row.success is True:
        # Count successful numeric answers as delivering the result of the whole chain.
        stages = replace(stages, final=stages.final | {item.item for item in code.truth})
    protocol = row.meta.get("protocol", "v1")
    board_audit = row.meta.get("unverified_items") if protocol == "v2" else None
    report = {
        "run_id": row.run_id, "task_id": row.task_id, "task_type": code.kind, "group": row.group,
        "protocol": protocol, "mode": mode, "items": _items_report(code, stages),
        "false_items": _ids(stages.false_claims), "final_extras": sorted(stages.extras),
        "leaked_items": _ids(None if stages.false_claims is None else stages.false_claims & stages.extras),
        "unverified_items": list(board_audit) if isinstance(board_audit, list) else _ids(stages.unverified),
        **{key: row.meta[key] for key in REVIEW_STATS if key in row.meta},
    }
    return {**report, **aggregate([report]), "source_metrics": source_report(metrics or {})}


def aggregate(runs: Iterable[dict]) -> dict:
    rows = list(runs)
    items = [item for row in rows for item in row["items"]]
    known = {stage: sum(item[stage] is not None for item in items) for stage in _STAGES}
    losses = Counter(item["loss"] for item in items)
    report = {
        "runs": len(rows), "truth_items": len(items), "modes": dict(Counter(row["mode"] for row in rows)),
        "final_extra_count": sum(len(row["final_extras"]) for row in rows),
        "funnel": {stage: sum(item[stage] is True for item in items) if known[stage] else None
                   for stage in _STAGES},
        "stage_known": known,
        "losses": {loss: losses[loss] for loss in _LOSSES},
        "loss_shares": {loss: losses[loss] / len(items) if items else None for loss in _LOSSES},
    }
    for count, key in (("false_claims", "false_items"), ("leaks", "leaked_items"),
                       ("unverified_acceptances", "unverified_items")):
        measured = [row[key] for row in rows if row[key] is not None]
        report[count] = sum(map(len, measured)) if measured else None
        report[count + "_known_runs"] = len(measured)
    return {**report, **review_totals(rows),
            "source_metrics": aggregate_metrics(row.get("source_metrics", {}) for row in rows)}


def _read_rows(path: Path) -> list[RunResult]:
    with path.open(encoding="utf-8") as stream:
        rows = []
        for line in stream:
            if line.strip():
                try:
                    rows.append(RunResult(**json.loads(line)))
                except json.JSONDecodeError:
                    if line.endswith("\n"):
                        raise
        return rows


def _resolve(exp: Path, ref: str) -> Path:
    path = Path(ref)
    if path.is_absolute():
        return path
    return next((root / path for root in (exp, *exp.parents, Path.cwd()) if (root / path).exists()),
                exp / path)


def _source_groups(manifest: dict) -> dict[tuple[str, str], str]:
    groups = {}
    for source in manifest.get("combined_from", []):
        path, _, mapping = source.rpartition(":")
        for name in mapping.split(","):
            original, _, renamed = name.partition("=")
            groups[str(Path(path)), renamed or original] = original
    return groups


@dataclass(frozen=True)
class _Attempt:
    origin: Path
    run_id: str
    row: RunResult
    is_latest: bool
    attempt_count: int

    def handoffs(self) -> list[HandoffEvent]:
        marker = Ledger(self.origin / "ledger.jsonl").attempt_start(self.run_id)
        start = self.row.meta.get("attempt_start")
        if (marker and start != marker) or (start is None and not self.is_latest):
            return []
        path = self.origin / "handoffs" / f"{self.run_id}.jsonl"
        if path.is_file():
            return [event for event in read_events(path) if event.run_id == self.run_id
                    and event.ts >= (start or marker)]
        return []

    def transcript(self, transcripts: list[PiTranscript]) -> PiTranscript | None:
        start = self.row.meta.get("attempt_start")
        if start is None and self.is_latest and not self.row.meta.get("pi_log_dir"):
            start = Ledger(self.origin / "ledger.jsonl").attempt_start(self.run_id) or None
        return match_transcript(transcripts, self.row, start, single_attempt=self.attempt_count == 1)


def _pi_logs(origins: set[Path]) -> dict[tuple[Path, str], list[PiTranscript]]:
    grouped = defaultdict(list)
    for origin in sorted(origins):
        for transcript in directory_transcripts(origin / "pi"):
            grouped[origin, transcript.run_id].append(transcript)
        for path in sorted(origin.glob("pi-logs*.tgz")):
            try:
                for transcript in archive_transcripts(path):
                    grouped[origin, transcript.run_id].append(transcript)
            except tarfile.TarError as exc:
                raise ValueError(f"Could not read Pi archive {path}: {exc}") from exc
    return grouped


def _run(attempt: _Attempt, task: Task, code: CodeItems, graph: codegraph.CodeGraph, manifest: dict,
         logs: dict[tuple[Path, str], list[PiTranscript]]) -> dict:
    row = attempt.row
    if row.group in _CORE_GROUPS:
        events = attempt.handoffs()
        window = int(row.meta.get("window", manifest.get("small_window", config.SMALL_WINDOW)))
        metrics = core_metrics(row, task, graph, window, events)
        if events:
            return _run_report(row, code, logged_stages(code, events, protocol=row.meta.get("protocol", "v1")),
                               "handoff", metrics)
        return _run_report(row, code, _post_hoc(code, row, graph, window), "trace", metrics)
    if row.group == "B0":
        return _run_report(row, code, _whole_prompt(code, row), "whole_prompt")
    if row.group in {"A", "B"}:
        transcript = attempt.transcript(logs.get((attempt.origin, attempt.run_id), []))
        return _run_report(row, code, _pi_stages(code, row, transcript), "pi" if transcript else "answer_only",
                           pi_metrics(row, task, graph, transcript))
    final, extras = code.final(row.answer_text)
    return _run_report(row, code, _Stages(None, None, None, final, extras), "answer_only")


def _group_reports(rows: Iterable[dict]) -> dict:
    by_group = defaultdict(list)
    for row in rows:
        by_group[row["group"]].append(row)
    groups = {}
    for group, group_rows in sorted(by_group.items()):
        summaries = {kind: aggregate(row for row in group_rows if row["task_type"] == kind)
                     for kind in sorted({row["task_type"] for row in group_rows})}
        groups[group] = {**aggregate(group_rows), "by_task_type": summaries}
    return groups


def _identity(row: RunResult) -> tuple[str, str]:
    return row.meta.get("protocol", "v1"), row.run_id


def analyze(exp: Path) -> dict:
    exp = exp.resolve()
    manifest = json.loads((exp / "exp.json").read_text(encoding="utf-8"))
    tasks = {task.id: task for task in read_tasks(_resolve(exp, manifest["tasks"]))}
    rows = _read_rows(exp / "results.jsonl")
    latest = {_identity(row): row for row in rows}
    valid = {_identity(row): row for row in rows if not row.error.startswith("infra:")}
    copies = Counter(map(_identity, rows))
    protocols_per_run = Counter(run_id for _, run_id in latest)

    def report_key(protocol: str, run_id: str) -> str:
        return f"{protocol}:{run_id}" if protocols_per_run[run_id] > 1 else run_id

    source_groups = _source_groups(manifest)
    by_task: dict[str, list[_Attempt]] = defaultdict(list)
    for key, row in sorted(valid.items(), key=lambda item: (item[0][1], item[0][0])):
        _, run_id = key
        if row.task_id not in tasks:
            raise ValueError(f"Task {row.task_id!r} is missing from the experiment manifest's task file")
        if tasks[row.task_id].type not in TASK_TYPES:
            continue
        reference = row.meta.get("source_exp")
        origin = _resolve(exp, reference) if reference else exp
        original = source_groups.get((str(Path(reference or "")), row.group), row.group)
        if not _RUN_ID.fullmatch(run_id) or not _RUN_ID.fullmatch(original):
            raise ValueError("Invalid run ID in experiment")
        source_id = original + run_id[len(row.group):] if run_id.startswith(row.group + "-") else run_id
        by_task[row.task_id].append(_Attempt(origin, source_id, row, latest[key] is row, copies[key]))
    logs = _pi_logs({attempt.origin for attempts in by_task.values() for attempt in attempts
                     if attempt.row.group in {"A", "B"}})

    repos: dict[tuple, list[Task]] = defaultdict(list)
    for task_id in by_task:
        task = tasks[task_id]
        repos[task.repo_seed, task.repo_tokens, task.embedding, json.dumps(task.repo, sort_keys=True)].append(task)
    reports = {}
    for repo_tasks in repos.values():
        with TemporaryDirectory(prefix="ases-fidelity-") as directory:
            checkout = Path(directory) / "repo"
            pristine = None
            for task in sorted(repo_tasks, key=lambda task: bool(task.meta.get("patch"))):
                attempts = by_task[task.id]
                workdirs = (attempt.origin / "work" / attempt.run_id for attempt in attempts)
                existing = next((path for path in workdirs if path.is_dir() and not path.is_symlink()), None)
                patched = bool(task.meta.get("patch"))
                if patched and pristine is not None:
                    rmtree(checkout)
                    pristine = None
                if existing is None and pristine is not None:
                    graph = pristine
                else:
                    root = existing or prepare_workdir(task, checkout)
                    graph = codegraph.build(root, include_tests=bool(task.repo and task.repo.get("kind") == "real"))
                    if existing is None and not patched:
                        pristine = graph
                code = CodeItems(task, graph)
                for attempt in attempts:
                    reports[report_key(*_identity(attempt.row))] = _run(attempt, task, code, graph, manifest, logs)
                if existing is None and patched:
                    rmtree(checkout)
    by_protocol = defaultdict(list)
    for row in reports.values():
        by_protocol[row["protocol"]].append(row)
    return {
        "runs": reports, "groups": _group_reports(reports.values()),
        "by_protocol": {protocol: {**aggregate(protocol_rows), "groups": _group_reports(protocol_rows)}
                        for protocol, protocol_rows in sorted(by_protocol.items())},
        "infra_attempts": sum(row.error.startswith("infra:") for row in rows),
        "infra_excluded": sorted(report_key(*key) for key in latest.keys() - valid.keys()),
    }


def render_markdown(report: dict, group_names: dict[str, str]) -> str:
    lines = [
        "# 交接保真度", "",
        "S1 可见，S2 被提出，S3 被保留，S4 作答。分母为已测量的真值项。"
        "各阶段独立记录，直接猜中的条目也计入 S4。损失占比以该行全部真值项为分母。", "",
        "历史 C/C1 的 S1 来自工具轨迹回放，S2/S3 缺失。Pi 的 S3 缺少最终上下文记录。"
        "表中「—」表示缺少观测。T2、T8 答对的题各跳都算作答；答错的题按答复中的名称或定位证据统计各跳。", "",
        "| 组别 | 题型 | 运行 | 真值项 | S1 可见 | S2 被提出 | S3 被保留 | S4 作答 | 误报 | 泄漏 | 最终多报 | 未核验采信 |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    loss_lines = [
        "", "## 损失分布", "",
        "| 组别 | 题型 | " + " | ".join(_LOSSES.values()) + " |",
        "| --- | --- | " + " | ".join(["---:"] * len(_LOSSES)) + " |",
    ]
    sources = [
        "", "## 导航与原文取回", "",
        "定位代价是进入答案证据所在区域的平均展开次数，仅统计已定位的运行。"
        "一层地图按打开目录页、区域或原文计次。命中按同一文件的行区间重叠判定。"
        "比例按已观测的次数或估算 token 总数计算。历史工具按轨迹回放，缺失或不适用显示为「—」。", "",
        "| 组别 | 题型 | 展开 | 最大深度 | 定位代价 | 无效展开 | 无效展开比例 | 取回 | 命中 | 命中率 | 浪费 token 占比 | 重复取回 |",
        "| --- | --- | " + " | ".join(["---:"] * 10) + " |",
    ]
    for group, summary in sorted(report["groups"].items()):
        name = group_names.get(group, group)
        label = f"{name}（{group}）" if name != group else group
        for kind, data in [("全部", summary), *summary["by_task_type"].items()]:
            sources.append("| " + " | ".join([label, kind, *source_cells(data["source_metrics"])]) + " |")
            stages = ["—" if data["funnel"][stage] is None
                      else f"{data['funnel'][stage]}/{data['stage_known'][stage]}" for stage in _STAGES]
            metrics = [str(data[key]) if data[key] is not None else "—"
                       for key in ("false_claims", "leaks", "final_extra_count", "unverified_acceptances")]
            lines.append("| " + " | ".join([label, kind, str(data["runs"]), str(data["truth_items"]),
                                             *stages, *metrics]) + " |")
            losses = [f"{data['losses'][key]}（{data['loss_shares'][key]:.1%}）"
                      if data["loss_shares"][key] is not None else "—" for key in _LOSSES]
            loss_lines.append("| " + " | ".join([label, kind, *losses]) + " |")
    lines.extend(loss_lines)
    lines.extend(sources)
    protocols = report.get("by_protocol", {})
    if protocols.keys() - {"v1"}:
        lines.extend(["", "## 按协议的损失分布", "",
                      "| 协议 | 组别 | 题型 | " + " | ".join(_LOSSES.values()) + " |",
                      "| --- | --- | --- | " + " | ".join(["---:"] * len(_LOSSES)) + " |"])
        for protocol, summary in sorted(protocols.items()):
            for group, by_group in sorted(summary["groups"].items()):
                for kind, data in [("全部", by_group), *by_group["by_task_type"].items()]:
                    losses = [f"{data['losses'][key]}（{data['loss_shares'][key]:.1%}）"
                              if data['loss_shares'][key] is not None else "—" for key in _LOSSES]
                    lines.append("| " + " | ".join([protocol, group, kind, *losses]) + " |")
    reviews = [(group, data) for group, data in sorted(report["groups"].items()) if REVIEW_STATS.keys() & data.keys()]
    if reviews:
        lines.extend(["", "## 作答复核", "", "| 组别 | 冲突（发现 / 已裁决 / 未决） | 核验（检查 / 保留 / 移除 / 未核验） |",
                      "| --- | --- | --- |"])
        lines.extend("| " + " | ".join((group, *review_cells(data))) + " |" for group, data in reviews)
    lines.extend(["", f"排除 {report['infra_attempts']} 条基础设施失败记录，"
                  f"其中 {len(report['infra_excluded'])} 个运行没有可用的重试结果。", ""])
    return "\n".join(lines)


def _run_cli(args: argparse.Namespace) -> None:
    report = analyze(args.exp)
    glossary = config.REPO_ROOT / "docs" / "portal" / "glossary.json"
    names = {group: info["name"] for group, info in
             json.loads(glossary.read_text(encoding="utf-8"))["groups"].items()} if glossary.is_file() else {}
    out = args.out or args.exp
    out.mkdir(parents=True, exist_ok=True)
    write_markdown(out / "fidelity.json", json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
    print(write_markdown(out / "fidelity.md", render_markdown(report, names)))


def register(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser("fidelity", help="Measure information loss between model contexts")
    parser.add_argument("--exp", required=True, type=Path)
    parser.add_argument("--out", type=Path)
    parser.set_defaults(handler=_run_cli)
