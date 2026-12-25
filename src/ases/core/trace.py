"""Local JSON trace for context observability (design: docs/31).

One event stream, two artifacts under ``traces/``:

- ``<run>.jsonl``       raw events, one per line (streamed; crash-recoverable)
- ``<run>.spans.json``  structured span tree (per-step segments / evicts / llm / tools / experts)

Every event carries the acting ``agent`` (who produced it) and, where a piece of
work was triggered by a prior decision, a ``trigger`` string linking it back. LLM
and tool/expert spans additionally record their full ``input`` (prompt messages or
action arguments) and ``output`` (completion text or observation) so a run can be
replayed from the trace alone.

The recorder is a pure side channel: any write failure disables it and never
touches the solve path. ``ts``/``dur`` are measured wall-clock microseconds since
the run started; every other field is deterministic for a given run.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from threading import Lock
from typing import Callable, Iterator

from ases.context import Archive, ContextSpace
from ases.core.context_cost import attribute

SCHEMA = "ases.trace/v1"
_CREDENTIAL = re.compile(r"\b(?:sk-[\w-]{6,}|Bearer[ \t]+[\w./+=-]+)", re.I)
_LOG = logging.getLogger(__name__)


def reasoning_reserve() -> int:
    """Extra tokens reserved for hidden reasoning/thinking beyond ``max_tokens``.

    Some upstreams do not reliably limit hidden reasoning with ``max_tokens`` alone. Operators can set
    ``ASES_REASONING_RESERVE`` (tokens) so the preflight guard leaves headroom."""
    try:
        return max(0, int(os.environ.get("ASES_REASONING_RESERVE", "0")))
    except (TypeError, ValueError):
        return 0


def prompt_budget(prompt_tokens: int, window: int, max_tokens: int) -> dict:
    """Preflight budget for one LLM call: prompt + output + reasoning reserve vs the window."""
    reserve = reasoning_reserve()
    limit = window - max_tokens - reserve
    return {"prompt_tokens": prompt_tokens, "window": window, "max_tokens": max_tokens,
            "reasoning_reserve": reserve, "prompt_limit": limit, "ok": prompt_tokens <= limit}


def redact_credentials(text: str) -> str:
    return _CREDENTIAL.sub("[redacted]", text)


@dataclass
class TraceEvent:
    """One raw trace event (``ph`` is ``X`` done / ``i`` instant / ``M`` metadata)."""

    name: str
    cat: str
    ph: str
    ts: int
    tid: int = 1
    dur: int | None = None
    args: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        event = {"name": self.name, "cat": self.cat, "ph": self.ph, "ts": self.ts,
                 "tid": self.tid, "args": self.args}
        if self.dur is not None:
            event["dur"] = self.dur
        return event


class _Span:
    """Context manager recording a completed (``X``) span around a block of work."""

    def __init__(self, recorder: "TraceRecorder", name: str, cat: str, tid: int, args: dict) -> None:
        self._recorder = recorder
        self.name, self.cat, self.tid, self.args = name, cat, tid, args
        self._start = 0

    def __enter__(self) -> "_Span":
        self._start = self._recorder.now()
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        if exc_type is not None:
            self.args.setdefault("error", exc_type.__name__)
        self._recorder.record(self.name, self.cat, tid=self.tid,
                              dur_us=self._recorder.now() - self._start, args=self.args)
        return False


class TraceRecorder:
    """Append-only trace writer with graceful degradation (see module docstring)."""

    def __init__(self, path: Path, run_id: str, *, window: int = 0, protocol: str = "",
                 redact: Callable[[str], str] | None = None, clock: Callable[[], float] = time.monotonic,
                 ledger: object | None = None, git_commit: str = "", model_info: dict | None = None) -> None:
        self.path = path
        self.run_id = run_id
        self.window = window
        self.protocol = protocol
        self.jsonl_path = path.with_name(path.stem + ".jsonl")
        self.spans_path = path.with_name(path.stem + ".spans.json")
        self._redact = redact
        self._clock = clock
        self._t0 = clock()
        self._started_at = time.time()
        self._git_commit = git_commit
        self._ledger = ledger
        self._model_info = model_info
        self._lock = Lock()
        self._events: list[TraceEvent] = []
        root = path.parent.parent if path.parent.name == "traces" else path.parent
        self.space = ContextSpace(Archive(root, self.redact))
        self._prompt_segments: list[dict] = []
        self._stable_prefix: dict = {}
        self._lanes: dict[str, int] = {}
        self._next_lane = 1
        self._enabled = True
        self._finalized = False
        try:
            self.jsonl_path.parent.mkdir(parents=True, exist_ok=True)
            self.jsonl_path.write_text("", encoding="utf-8", newline="\n")
        except OSError:
            self._disable()

    # -- lifecycle --------------------------------------------------------------------------
    def _disable(self) -> None:
        self._enabled = False
        _LOG.warning("Could not write trace for %s", self.run_id)

    def disable(self) -> None:
        self._disable()

    def now(self) -> int:
        return int((self._clock() - self._t0) * 1_000_000)

    # -- redaction --------------------------------------------------------------------------
    def redact(self, value):
        """Recursively redact strings inside an ``args`` payload."""
        if isinstance(value, str):
            if self._redact is not None:
                value = self._redact(value)
            return redact_credentials(value)
        if isinstance(value, dict):
            return {self.redact(k): self.redact(v) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [self.redact(v) for v in value]
        return value

    # -- emit -------------------------------------------------------------------------------
    def _emit(self, name: str, cat: str, ph: str, tid: int, ts: int, dur: int | None, args: dict) -> None:
        if not self._enabled:
            return
        event = TraceEvent(name, cat, ph, ts, tid=tid, dur=dur, args=self.redact(args or {}))
        line = json.dumps(event.to_dict(), ensure_ascii=True, separators=(",", ":")) + "\n"
        with self._lock:
            if not self._enabled:
                return
            try:
                with self.jsonl_path.open("a", encoding="utf-8", newline="\n") as stream:
                    stream.write(line)
            except OSError:
                self._disable()
                return
            self._events.append(event)

    @staticmethod
    def _tag(args: dict | None, agent: str | None, trigger: str | None) -> dict:
        """Merge coordination fields into a copy of ``args`` (never mutating the caller's dict)."""
        payload = dict(args or {})
        if agent is not None:
            payload.setdefault("agent", agent)
        if trigger is not None:
            payload.setdefault("trigger", trigger)
        return payload

    def record(self, name: str, cat: str, *, tid: int = 1, dur_us: int | None = None,
               args: dict | None = None, agent: str | None = None, trigger: str | None = None) -> None:
        """Emit a span (``X`` when ``dur_us`` is given, else an instant ``i``)."""
        payload = self._tag(args, agent, trigger)
        if name == "compose":
            self._prompt_segments = payload.get("segments", [])
            self._stable_prefix = payload.get("stable_prefix", {})
        if name in {"llm_call", "expert_llm_call", "lead_triage"} and payload.get("request_id"):
            self._join_request(payload, tid, self._prompt_segments if name == "llm_call" else [])
        self._emit(name, cat, "X" if dur_us is not None else "i", tid, self.now(), dur_us, payload)

    def _join_request(self, args: dict, tid: int, segments: list[dict]) -> None:
        # The gateway commits the ledger before releasing the response. Match by id, never by
        # completion order: two experts may have the same region, token count and run id.
        if self._ledger is None:
            return
        try:
            entry = next((row for row in reversed(self._ledger.entries(args["run_id"]))
                          if row.get("request_id") == args["request_id"]), None)
            if entry is None:
                return
            args.update({k: entry[k] for k in ("model", "cache_hit", "cache_miss", "cost_usd", "secs",
                                                "rejected", "status", "prompt_tokens", "completion_tokens")
                         if k in entry})
            if not (manifest := entry.get("context")):
                return
            args["context"] = manifest
            args["attribution"] = attribute(entry, args.get("input", []), segments)
            link = {"request_id": args["request_id"], "agent": args.get("agent")}
            self.instant("context.output", "context", tid=tid, args={**link, **manifest})
            self.instant("context.cache", "context", tid=tid, args={
                **link, **manifest["prefix"], "reported": manifest["cache_reported"],
                "prompt_prefix": self._stable_prefix if segments else {},
                "cache_hit": entry["cache_hit"], "cache_miss": entry["cache_miss"]})
            if manifest["reasoning_overflow"]:
                args["error"] = "reasoning_overflow"
                self.instant("reasoning_overflow", "context", tid=tid, args={
                    **link, "addresses": [c["address"] for c in manifest["chunks"]],
                    "tokens": manifest["reasoning_tokens"], "limit": manifest["reasoning_limit"]})
        except Exception:  # malformed/legacy telemetry must not affect solving
            return

    def instant(self, name: str, cat: str, *, tid: int = 1, args: dict | None = None,
                agent: str | None = None, trigger: str | None = None) -> None:
        self._emit(name, cat, "i", tid, self.now(), None, self._tag(args, agent, trigger))

    @contextmanager
    def span(self, name: str, cat: str, *, tid: int = 1, args: dict | None = None,
             agent: str | None = None, trigger: str | None = None) -> Iterator[_Span]:
        with _Span(self, name, cat, tid, self._tag(args, agent, trigger)) as span:
            yield span

    def lane(self, name: str) -> int:
        """Allocate (once) a thread/lane id for an expert context, writing its thread name."""
        with self._lock:
            if name in self._lanes:
                return self._lanes[name]
            self._next_lane += 1
            tid = self._next_lane
            self._lanes[name] = tid
        self._emit("thread_name", "__metadata", "M", tid, 0, None, {"name": name})
        return tid

    # -- ledger enrichment ------------------------------------------------------------------
    def _enrich_llm_from_ledger(self) -> None:
        """Fill model/cache/cost/latency on llm spans from the gateway ledger (design §7).

        Each gateway call writes a ledger entry carrying the real model, cache split, cost and
        wall-clock cost/latency that the upstream response does not expose. We pair every
        ``llm_call``/``expert_llm_call`` event with a ledger entry for the same ``run_id`` by
        matching ``prompt_tokens`` (exact when usage is known, else first unused entry)."""
        if self._ledger is None:
            return
        events = [event for event in self._events
                  if event.name in {"llm_call", "expert_llm_call"} and event.args.get("run_id")
                  and not event.args.get("request_id") and event.args.get("error") != "preflight_overflow"]
        used: dict[str, set[int]] = {}
        for event in sorted(events, key=lambda e: e.ts):
            run_id = event.args.get("run_id")
            try:
                entries = [row for row in self._ledger.entries(run_id) if not row.get("request_id")]
            except Exception:  # noqa: BLE001 - enrichment is best effort, never fatal
                continue
            if not entries:
                continue
            taken = used.setdefault(run_id, set())

            def _rejected(entry: dict) -> bool:
                status = entry.get("status")
                return bool(entry.get("rejected")) or (isinstance(status, int) and status >= 400)

            prompt_tokens = event.args.get("prompt_tokens")
            target = None
            # Failed calls carry an ``error``; prefer the matching gateway rejection entry.
            if event.args.get("error"):
                target = next((i for i, entry in enumerate(entries)
                               if i not in taken and _rejected(entry)), None)
            if target is None:
                target = next((i for i, entry in enumerate(entries)
                               if i not in taken and entry.get("prompt_tokens") == prompt_tokens), None)
            if target is None:
                target = next((i for i, entry in enumerate(entries)
                               if i not in taken and entry.get("prompt_tokens") is not None), None)
            if target is None:
                continue
            taken.add(target)
            entry = entries[target]
            args = event.args
            args["model"] = entry.get("model")
            args["cache_hit"] = entry.get("cache_hit")
            args["cache_miss"] = entry.get("cache_miss")
            args["cost_usd"] = entry.get("cost_usd")
            args["secs"] = entry.get("secs")
            args["rejected"] = entry.get("rejected")
            args["status"] = entry.get("status")
            if entry.get("prompt_tokens") is not None:
                args["prompt_tokens"] = entry["prompt_tokens"]
            if entry.get("completion_tokens") is not None:
                args["completion_tokens"] = entry["completion_tokens"]

    # -- model / finalize -------------------------------------------------------------------
    def _attach_model_info(self) -> None:
        """Attach model identity (id / name / api / profile / context window) to every LLM span."""
        if not self._model_info:
            return
        info = self.redact(dict(self._model_info))
        for event in self._events:
            if event.name in {"llm_call", "expert_llm_call"}:
                for key, value in info.items():
                    event.args.setdefault(key, value)

    def finalize(self, outcome: str | None = None) -> None:
        """Write ``.spans.json`` (structured tree) from the in-memory event stream."""
        if self._finalized or not self._enabled:
            return
        self._finalized = True
        self._enrich_llm_from_ledger()
        self._attach_model_info()
        run = {"run_id": self.run_id, "window": self.window, "protocol": self.protocol,
               "outcome": outcome or "", "event_count": len(self._events),
               "started_at": self._started_at, "finished_at": time.time(), "git_commit": self._git_commit,
               "model": self.redact(dict(self._model_info)) if self._model_info else None}
        spans = build_span_tree(self._events, run)
        try:
            self.spans_path.parent.mkdir(parents=True, exist_ok=True)
            self.spans_path.write_text(json.dumps(spans, ensure_ascii=True, separators=(",", ":")) + "\n",
                                       encoding="utf-8", newline="\n")
        except OSError:
            self._disable()


def build_span_tree(events: list[TraceEvent], run: dict | None = None) -> dict:
    """Group a flat event stream into ``step`` sections (pure; unit-tested directly)."""
    ordered = sorted(events, key=lambda event: event.ts)
    steps: list[dict] = []
    current: dict | None = None

    def _section(ts: int) -> dict:
        nonlocal current
        current = {"step": 0, "ts_us": ts, "dur_us": 0, "prompt": None, "evicts": [], "loads": [],
                   "llm": [], "tools": [], "experts": [], "boards": [], "switches": [], "window": None,
                   "expert_compose": [], "expert_llm": [], "coverage": [], "premises": []}
        return current

    for event in ordered:
        if event.ph == "M" or event.name == "thread_name":
            continue  # metadata lane labels must not spawn a phantom step section
        if event.name == "step" and event.ph == "i":
            section = _section(event.ts)
            section["step"] = event.args.get("step", 0)
            steps.append(section)
            continue
        if current is None:
            if event.name in {"run", "started", "finished"}:
                continue
            section = _section(event.ts)
            steps.append(section)
        else:
            section = current
        if event.name == "compose":
            section["prompt"] = event.args.get("segments") and {
                "window": event.args.get("window"), "budget": event.args.get("budget"),
                "total_tokens": event.args.get("total_tokens"), "segments": event.args.get("segments", []),
                "offset": event.args.get("offset", 0), "stable_prefix": event.args.get("stable_prefix"),
                "dur_us": event.dur} or section["prompt"]
        elif event.name.startswith("context.") or event.name == "reasoning_overflow":
            event_data = {"name": event.name, **event.args}
            if event.name == "context.handoff":
                event_data["requests"] = [
                    {"request_id": call["request_id"], "archive_id": call["context"]["archive_id"],
                     "partial": call["context"]["partial"],
                     "addresses": [item["address"] for item in call["context"]["chunks"]]}
                    for call in (*section["expert_llm"], *section.get("lead", []))
                    if call.get("request_id") and call.get("context")]
            section.setdefault("context", []).append(event_data)
        elif event.name == "lead_triage":
            section.setdefault("lead", []).append(event.args)
        elif event.name == "evict":
            section["evicts"].append(event.args)
        elif event.name == "load":
            section["loads"].append(event.args)
        elif event.name == "llm_call":
            section["llm"].append({**event.args, "dur_us": event.dur})
        elif event.name.startswith("tool:"):
            section["tools"].append({**event.args, "action": event.name[len("tool:"):], "dur_us": event.dur})
        elif event.name.startswith("expert:"):
            section["experts"].append({**event.args, "role": event.name[len("expert:"):], "dur_us": event.dur})
        elif event.name.startswith("board."):
            section["boards"].append(event.args)
        elif event.name == "context_switch":
            section["switches"].append(event.args)
        elif event.name == "window":
            section["window"] = event.args
        elif event.name == "expert_compose":
            section["expert_compose"].append({**event.args, "dur_us": event.dur})
        elif event.name == "expert_llm_call":
            section["expert_llm"].append({**event.args, "dur_us": event.dur})
        elif event.name == "coverage":
            section["coverage"].append(event.args)
        elif event.name == "premises":
            section["premises"].append(event.args)
    for index, section in enumerate(steps):
        end = steps[index + 1]["ts_us"] if index + 1 < len(steps) else None
        if end is None:
            last = max((event.ts + (event.dur or 0) for event in ordered), default=section["ts_us"])
            end = max(last, section["ts_us"])
        section["dur_us"] = max(0, end - section["ts_us"])
        for prompt in (section["prompt"],):
            if prompt:
                prompt.pop("dur_us", None)
    meta = run or {}
    return {"schema": SCHEMA, "run": meta, "steps": steps}
