"""Project attempt-scoped ledger entries into small, public replay records."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Sequence
from math import isfinite
from pathlib import Path

from ases.call_chart import Call
from ases.ledger import Ledger


# Aligned with the sampled chart: elapsed ms, caller, input, cache hit (0 or 1), cumulative tokens and billionths of a dollar.
type ReplayCall = tuple[int | None, str, int | None, int | None, int, int | None]
NANODOLLARS_PER_DOLLAR = 1_000_000_000

ASES_GROUPS = frozenset({"C", "C1", "Cv1", "C1v1"})


def caller(group: str, run_id: str, parent: str) -> str:
    if group == "B0":
        return "b"
    if group not in ASES_GROUPS:
        return "a"
    if run_id == parent:
        return "o"
    suffix = run_id.removeprefix(parent + ".").partition(".")[0]
    if re.fullmatch(r"w[1-9]\d*", suffix):
        return suffix
    return {"expert": "e", "index": "i", "lead": "l"}.get(suffix, "?")


def _upstream_failure(entry: dict) -> bool:
    # Auth/billing/server failures (e.g. the overnight HTTP 402) never reached the model: no tokens, no cost.
    # Runs are re-run after such failures; old ledgers without an attempt marker still hold them.
    status = entry.get("status", 200)
    return (status in {401, 402, 403} or status >= 500) and not entry.get("prompt_tokens") \
        and not entry.get("completion_tokens") and not entry.get("cost_usd")


def attempt_entries(entries: Sequence[dict], start: float) -> list[dict]:
    entries = [entry for entry in entries if entry.get("ts", start) >= start and not _upstream_failure(entry)]
    if all("ts" in entry for entry in entries):
        entries.sort(key=lambda entry: entry["ts"])
    return entries


class FamilyCalls:
    """Read each ledger once and match complete dot-separated run ID prefixes."""

    def __init__(self, path: Path) -> None:
        self.ledger = Ledger(path)
        self.families: dict[str, list[dict]] = defaultdict(list)
        for entry in self.ledger.entries():
            if not isinstance(run_id := entry.get("run_id"), str):
                continue
            self.families[run_id].append(entry)
            for match in re.finditer(r"\.", run_id):
                self.families[run_id[:match.start()]].append(entry)

    def attempt(self, run_id: str) -> tuple[float, list[dict]]:
        start = self.ledger.attempt_start(run_id)
        return start, attempt_entries(self.families.get(run_id, ()), start)


def replay_calls(entries: Sequence[dict], series: Sequence[Call], group: str,
                 parent: str, start: float) -> list[ReplayCall]:
    if not entries:
        return []
    origin = (start or entries[0]["ts"]) if all("ts" in entry for entry in entries) else None
    tokens = 0
    cost = 0.0
    cost_known = True
    replay = []
    for entry, (_, used, _) in zip(entries, series, strict=True):
        tokens += used or 0
        usd = entry.get("cost_usd")
        cost_known &= type(usd) in (int, float) and isfinite(usd)
        if cost_known:
            cost += usd
        elapsed = round((entry["ts"] - origin) * 1000) if origin is not None else None
        hit = entry.get("cache_hit")
        replay.append((elapsed, caller(group, entry["run_id"], parent),
                       entry.get("prompt_tokens", 0) if used is not None else None,
                       int(hit > 0) if used is not None and type(hit) is int else None,
                       tokens, round(cost * NANODOLLARS_PER_DOLLAR) if cost_known else None))
    return replay


def sampled_replay(sample: Sequence[Call], series: Sequence[Call],
                   replay: Sequence[ReplayCall]) -> list[ReplayCall]:
    by_ordinal = {call[0]: detail for call, detail in zip(series, replay)}
    return [by_ordinal[ordinal] for ordinal, _, _ in sample] if by_ordinal else []
