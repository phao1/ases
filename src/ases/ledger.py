"""Append-only JSONL accounting for gateway calls."""

import json
from hashlib import sha256
from math import fsum
from pathlib import Path
from tempfile import TemporaryDirectory

from ases.platform import atomic_replace, open_locked


class Ledger:
    def __init__(self, path: Path) -> None:
        self.path = path

    def _caps_path(self, run_id: str) -> Path:
        return self.path.with_suffix(self.path.suffix + ".caps") / sha256(run_id.encode()).hexdigest()

    def set_run_caps(self, run_id: str, caps: tuple[int, float | None] | None) -> None:
        """Share a scaled task's effective limits with an in-process or standalone gateway."""
        path = self._caps_path(run_id)
        if caps is None:
            path.unlink(missing_ok=True)
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=path.parent) as temp:
            staged = Path(temp) / "caps"
            staged.write_text(json.dumps(caps, allow_nan=False), encoding="ascii", newline="\n")
            atomic_replace(staged, path)

    def run_caps(self, run_id: str) -> tuple[int, float | None] | None:
        try:
            calls, usd = json.loads(self._caps_path(run_id).read_text(encoding="ascii"))
            return calls, usd
        except FileNotFoundError:
            return None

    def _attempt_path(self, run_id: str) -> Path:
        return self.path.with_suffix(self.path.suffix + ".attempts") / sha256(run_id.encode()).hexdigest()

    def set_attempt_start(self, run_id: str, ts: float) -> None:
        """Mark the start of a (re-)run: earlier entries with the same run_id belong to old attempts."""
        path = self._attempt_path(run_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=path.parent) as temp:
            staged = Path(temp) / "attempt"
            staged.write_text(json.dumps(ts, allow_nan=False), encoding="ascii", newline="\n")
            atomic_replace(staged, path)

    def attempt_start(self, run_id: str) -> float:
        try:
            return float(json.loads(self._attempt_path(run_id).read_text(encoding="ascii")))
        except FileNotFoundError:
            return 0.0

    def record(self, entry: dict) -> None:
        line = json.dumps(entry, allow_nan=False) + "\n"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open_locked(self.path, "a", encoding="utf-8", newline="\n") as file:
            file.write(line)

    def entries(self, run_id: str | None = None, *, family: bool = False, since: float = 0.0) -> list[dict]:
        """Entries for `run_id`; with `family`, also its sub-runs (`<run_id>.<role>`).

        `since` drops entries recorded before that time (a resumed run must not inherit the
        calls, cost or provider errors of an earlier attempt with the same run_id)."""
        try:
            with open_locked(self.path, "r", encoding="utf-8", shared=True) as file:
                entries = [json.loads(line) for line in file if line.strip()]
        except FileNotFoundError:
            return []
        if since:
            entries = [entry for entry in entries if entry.get("ts", since) >= since]  # no ts: keep
        if run_id is None:
            return entries
        return [entry for entry in entries if entry.get("run_id") == run_id
                or (family and str(entry.get("run_id", "")).startswith(run_id + "."))]

    def summary(self, run_id: str, *, family: bool = False, since: float = 0.0) -> dict:
        return summarize(self.entries(run_id, family=family, since=since))

    def attempt_entries(self, run_id: str) -> list[dict]:
        entries = self.entries(run_id, family=True, since=self.attempt_start(run_id))
        if all("ts" in entry for entry in entries):
            entries.sort(key=lambda entry: entry["ts"])
        return entries

    def total_cost(self) -> float:
        return fsum(entry.get("cost_usd", 0) for entry in self.entries())


def summarize(entries: list[dict]) -> dict:
    delivered = [entry for entry in entries
                 if not entry.get("rejected") and 200 <= entry.get("status", 200) < 300]
    counts = {
        field: sum(entry.get(field, 0) for entry in entries)
        for field in ("prompt_tokens", "completion_tokens", "cache_hit", "cache_miss")
    }
    estimated = sum(bool(entry.get("usage_estimated")) for entry in entries)
    if written := sum(entry.get("cache_write", 0) for entry in entries):
        counts["cache_write"] = written
    return {
        "n_calls": len(entries),
        "rejected": sum(bool(entry.get("rejected")) for entry in entries),
        "max_prompt_tokens": max((entry.get("prompt_tokens", 0) for entry in entries), default=0),
        # Largest prompt+completion actually handed back to an agent (the window invariant).
        "max_delivered_tokens": max((entry.get("prompt_tokens", 0) + entry.get("completion_tokens", 0)
                                     for entry in delivered), default=0),
        "unmetered": sum(bool(entry.get("unmetered")) for entry in entries),
        **({"usage_estimated": estimated} if estimated else {}),
        **counts,
        "cost_usd": fsum(entry.get("cost_usd", 0) for entry in entries),
        "secs": fsum(entry.get("secs", 0) for entry in entries),
    }
