"""Local JSON trace for context observability (design: docs/31).

One event stream, three artifacts under ``traces/``:

- ``<run>.jsonl``       raw events, one per line (streamed; crash-recoverable)
- ``<run>.json``        Chrome Trace Event Format (Perfetto / chrome://tracing / speedscope)
- ``<run>.spans.json``  structured span tree (per-step segments / evicts / llm / experts)

The recorder is a pure side channel: any write failure disables it and never
touches the solve path. ``ts``/``dur`` are measured wall-clock microseconds since
the run started; every other field is deterministic for a given run.
"""

from __future__ import annotations

import json
import logging
import re
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from threading import Lock
from typing import Callable, Iterator

SCHEMA = "ases.trace/v1"
_CREDENTIAL = re.compile(r"\b(?:sk-[\w-]{6,}|Bearer[ \t]+[\w./+=-]+)", re.I)
_LOG = logging.getLogger(__name__)


def redact_credentials(text: str) -> str:
    return _CREDENTIAL.sub("[redacted]", text)


@dataclass
class TraceEvent:
    """One Chrome-Trace-compatible event (``ph`` is ``X``/``i``/``M``)."""

    name: str
    cat: str
    ph: str
    ts: int
    tid: int = 1
    dur: int | None = None
    args: dict = field(default_factory=dict)

    def chrome(self) -> dict:
        event = {"name": self.name, "cat": self.cat, "ph": self.ph, "ts": self.ts, "pid": 1,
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
                 redact: Callable[[str], str] | None = None, clock: Callable[[], float] = time.monotonic) -> None:
        self.path = path
        self.run_id = run_id
        self.window = window
        self.protocol = protocol
        self.jsonl_path = path.with_name(path.stem + ".jsonl")
        self.spans_path = path.with_name(path.stem + ".spans.json")
        self._redact = redact
        self._clock = clock
        self._t0 = clock()
        self._lock = Lock()
        self._events: list[TraceEvent] = []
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
        line = json.dumps(event.chrome(), ensure_ascii=True, separators=(",", ":")) + "\n"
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

    def record(self, name: str, cat: str, *, tid: int = 1, dur_us: int | None = None,
               args: dict | None = None) -> None:
        """Emit a span (``X`` when ``dur_us`` is given, else an instant ``i``)."""
        self._emit(name, cat, "X" if dur_us is not None else "i", tid, self.now(), dur_us, args or {})

    def instant(self, name: str, cat: str, *, tid: int = 1, args: dict | None = None) -> None:
        self._emit(name, cat, "i", tid, self.now(), None, args or {})

    @contextmanager
    def span(self, name: str, cat: str, *, tid: int = 1, args: dict | None = None) -> Iterator[_Span]:
        with _Span(self, name, cat, tid, args or {}) as span:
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

    # -- finalize ---------------------------------------------------------------------------
    def finalize(self, outcome: str | None = None) -> None:
        """Write ``.json`` (Chrome view) and ``.spans.json`` (tree) from the event stream."""
        if self._finalized or not self._enabled:
            return
        self._finalized = True
        run = {"run_id": self.run_id, "window": self.window, "protocol": self.protocol,
               "outcome": outcome or "", "event_count": len(self._events)}
        chrome = {"schema": SCHEMA, "run": run, "displayTimeUnit": "ms",
                  "traceEvents": [event.chrome() for event in self._events]}
        spans = build_span_tree(self._events, run)
        for target, payload in ((self.path, chrome), (self.spans_path, spans)):
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(json.dumps(payload, ensure_ascii=True, separators=(",", ":")) + "\n",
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
                "offset": event.args.get("offset", 0), "dur_us": event.dur} or section["prompt"]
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
