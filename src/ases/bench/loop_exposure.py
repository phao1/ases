"""Report activation separately from paired scores. Unknown counters are not zero."""

from collections import Counter

from .schema import RunResult


def _counter(meta: dict, group: str, *keys: str) -> str:
    record = meta.get(group)
    if not isinstance(record, dict) or not all(type(record.get(k)) is int and record[k] >= 0 for k in keys):
        return "unknown"
    return "active" if any(record[k] for k in keys) else "inactive"


def _consult(plans: object) -> str:
    if not isinstance(plans, list):
        return "unknown"
    if not plans:
        return "unused"
    combined = False
    for plan in plans:
        keys = ("requested", "planned", "completed", "expert_calls", "expert_replies", "failures")
        if (not isinstance(plan, dict) or not all(type(plan.get(k)) is int for k in keys)
                or not 0 < plan["completed"] == plan["planned"] <= plan["requested"]
                or plan["failures"] or not 0 < plan["expert_calls"] == plan["expert_replies"]):
            return "failed"
        combined |= plan["requested"] > plan["planned"]
    return "active" if combined else "inactive"


def _event(variable: str, meta: dict, other: dict) -> str:
    if variable == "consult_rounds":
        return _consult(meta.get("consult_plans"))
    if variable == "split":
        old = other.get("partition", {}).get("placement")
        new = meta.get("partition", {}).get("placement")
        if not old or not new:
            return "unknown"
        return "active" if old != new else "inactive"
    if variable == "global_view":
        view = meta.get("query_navigation", {})
        if type(view.get("map_changed")) is not bool:
            return "unknown"
        return "active" if view["map_changed"] else "inactive"
    if variable == "consistency":
        return _counter(meta, "consistency", "obsolete_source_views", "obsolete_grep_views", "obsolete_board_views")
    if variable == "merge":
        keys = ("pending", "no_target", "not_called")
        if _counter(meta, "item_proof", *keys) == "unknown":
            return "unknown"
        stats = meta["item_proof"]
        called = stats["pending"] - stats["no_target"] - stats["not_called"]
        return "unknown" if called < 0 else "active" if called else "inactive"
    if variable == "handoff":
        return _counter(meta, "handoff_metrics", "handoff_limited")
    if variable == "recall":
        return _counter(meta, "recall", "recalled_turns")
    return "unknown"


def exposure(variable: str, rows: dict[str, RunResult], paired: dict[str, RunResult],
             counts: dict[str, dict] | None = None) -> dict[str, int]:
    events: Counter[str] = Counter()
    for key, row in rows.items():
        event = _event(variable, row.meta, paired[key].meta)
        if event == "active" and variable == "split" and counts is not None and not counts[key]["expert_calls"]:
            event = "unused"
        events[event] += 1
    return {name: events[name] for name in ("active", "inactive", "unused", "failed", "unknown")}
