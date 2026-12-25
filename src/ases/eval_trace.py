"""Parse the two agent log formats into a bounded timeline and full counts."""

from __future__ import annotations

import json
import re
from collections import Counter, deque
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from math import isfinite

from ases.core.edit_recovery import HTTP_ERROR, REPLY_CODES, TEST_RESULTS, TURN_KINDS, reply_category
from ases.core.source_metrics import numeric_metrics
from ases.privacy import SecretRedactor

_ANSI = re.compile(r"(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-_]")
_LINES = re.compile(r"[^\r\n]+")
_STDOUT = re.compile(r"(?:\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:\d\d)\s+)?"
                     r"(?:(?:\[stdout\]|stdout F|data:)\s*)?(?=[{\[])")
_TEXT_LIMIT = 4_000
_INPUT_LIMIT = 2_000
_ABILITY = {"read_symbol": "map", "callers": "map", "impact": "map", "read": "knowledge",
            "ask_region": "experts", "expand": "overview", "board": "board", "consult": "consult"}


# Only exact, pre-request errors are portable. Never retain arbitrary error text.
_STARTUP_ERRORS = {
    "Supply OPENAI_BASE_URL, ANTHROPIC_BASE_URL or provider.options.baseURL": "missing_base_url",
    "Cannot read default OpenCode configuration as JSON or JSONC": "invalid_default_config",
    "Missing environment variable for baseURL": "missing_base_url_env",
    "Missing environment variable for apiKey": "missing_key_env",
    "Supply a model with --model provider/model": "missing_model",
    "Supply a task prompt as an argument or on stdin": "missing_prompt",
    "Task workdir must be a directory": "invalid_workdir",
}
STARTUP_CODES = frozenset(_STARTUP_ERRORS.values())

# These strings come from the edit loop and EvalToolClient. The observation can
# include arbitrary upstream output. Only carry fixed categories into reports.
_UNUSABLE = "8 consecutive unusable model replies. Last observation: "
_GUIDANCE = ". Call exactly one listed function per turn. Use done when the task is complete."


def _stop_details(message: str) -> dict:
    if message == "Step limit reached":
        return {"stop_code": "step_limit"}
    if message == "Model call limit reached":
        return {"stop_code": "call_limit"}
    if not message.startswith(_UNUSABLE):
        return {}
    result: dict[str, str | int] = {"stop_code": "unusable"}
    reason = message.removeprefix(_UNUSABLE).removesuffix(_GUIDANCE)
    if (code := reply_category(reason)) != "other":
        result["last_reply"] = code
    if match := HTTP_ERROR.fullmatch(reason):
        result["last_http_status"] = int(match[1])
    return result


def _startup_code(message: object) -> str | None:
    return _STARTUP_ERRORS.get(message.strip()) if isinstance(message, str) else None


def strip_ansi(text: str) -> str:
    return _ANSI.sub("", text)


def _clean(text: str) -> str:
    return strip_ansi(text).encode("utf-8", errors="replace").decode("utf-8")


def _number(value: object) -> int | float | None:
    if type(value) in (int, float) and 0 <= value < 2**63:
        return value
    return None


def _float(value: str) -> float | None:
    number = float(value)
    return number if isfinite(number) else None


def records(text: str, *, shape: dict | None = None) -> Iterator[dict]:
    """Read top-level events. Never search for JSON after arbitrary log text."""
    text = strip_ansi(text)
    decoder = json.JSONDecoder(parse_constant=lambda _: None, parse_float=_float)
    end = 0
    for match in _LINES.finditer(text):
        if match.start() < end:
            continue
        line = match[0].lstrip("\ufeff \t")
        if not (prefix := _STDOUT.match(line)):
            continue
        try:
            value, end = decoder.raw_decode(text, match.end() - len(line) + prefix.end())
        except (ValueError, RecursionError):
            continue
        if shape is not None:
            shape["json_values"] = shape.get("json_values", 0) + 1
            if prefix.end():
                shape["prefixed"] = True
        if isinstance(value, dict):
            yield value
        elif isinstance(value, list):
            yield from (event for event in value if isinstance(event, dict))


def _text(value: object) -> str:
    if isinstance(value, str):
        return _clean(value)
    if value is None:
        return ""
    if isinstance(value, list) and all(isinstance(item, dict) and isinstance(item.get("text"), str) for item in value):
        return "\n".join(_clean(item["text"]) for item in value)
    try:
        return _clean(json.dumps(value, ensure_ascii=False, separators=(",", ":")))
    except (ValueError, RecursionError):
        return ""


OPENING_COUNTERS = ("opening_regions", "opening_replies", "opening_evidence", "opening_calls",
                    "opening_peak", "opening_ms", "opening_tokens")


def cutoff_samples(value: object) -> list[dict]:
    samples = []
    for row in value[:16] if isinstance(value, list) else ():
        if not isinstance(row, dict) or type(step := row.get("step")) is not int or not 1 <= step <= 200:
            continue
        if samples and step <= samples[-1]["step"]:
            continue
        sample = {"step": step}
        for name in ("before", "at", "after"):
            pair = row.get(name)
            if (isinstance(pair, list) and len(pair) == 2 and all(type(n) is int for n in pair)
                    and 0 <= pair[1] <= pair[0] <= 200_000):
                sample[name] = pair
        samples.append(sample)
    return samples


def query_metrics(value: dict) -> dict:
    """Expose only the known mode and bounded counts for the initial task map."""
    if value.get("global_view") != "query":
        return {}
    result = {"global_view": "query"}
    details = value.get("query_navigation")
    if isinstance(details, dict) and isinstance(details.get("map_changed"), bool):
        keys = ("matched_units", "changed_nodes")
        if all(type(details.get(k)) is int and 0 <= details[k] < 2**63 for k in keys):
            result["query_navigation"] = {k: details[k] for k in (*keys, "map_changed")}
    return result


def _telemetry(value: dict) -> dict:
    counters = ("splits", "regions", "window", "requested_window", "max_delivered_tokens", "time_limit_s",
                *OPENING_COUNTERS,
                "output_cutoffs", "reasoning_cutoffs", "extended_output", "resumed_after_cutoff", "recovery_expert",
                "reasoning_wait_ms", "reasoning_output_tokens", "focused_turns", "closing_turns",
                "focus_after", "reasoning_relapses",
                "after_focus_turns", "after_focus_cutoffs", "archived_reads", "archive_references", "archive_rereads",
                "last_test_step", *(f"turns_{kind}" for kind in TURN_KINDS),
                "step_limit", "step_closing_turns", "last_change_step",
                "last_passed_test_step", "verified_test_step", "early_finish_step", "done_step",
                "unmetered", "rejected", "opencode_steps", "new_files", "expert_claims", "retained_claims",
                "board_claims", "reviewed_claims", "stale_claims", "conflicting_claims")
    result = {key: value[key] for key in counters if key in value and
              (type(value[key]) is int and _number(value[key]) is not None or key == "regions" and value[key] is None)}
    if isinstance(status := value.get("last_test_result"), str) and status in TEST_RESULTS:
        result["last_test_result"] = status
    if samples := cutoff_samples(value.get("reasoning_samples")):
        result["reasoning_samples"] = samples
    tail = value.get("unusable_tail")
    if (isinstance(tail, list) and 1 <= len(tail) <= 8
            and all(isinstance(item, str) and item in REPLY_CODES for item in tail)):
        result["unusable_tail"] = tail
    if value.get("opencode_config") in ("default", "no_default_file", "provider_not_found", "no_base_url"):
        result["opencode_config"] = value["opencode_config"]
    if value.get("opencode") in ("scout", "native"):
        result["opencode"] = value["opencode"]
    if value.get("scout_handoff") in ("time", "rounds") and result.get("opencode") == "scout":
        result["scout_handoff"] = value["scout_handoff"]
    if value.get("timed_out") is True:
        result["timed_out"] = True
    if value.get("simulated") is True:
        result["simulated"] = True
    if value.get("opencode_status") in ("pending", "running", "succeeded", "failed"):
        result["opencode_status"] = value["opencode_status"]
    if isinstance(version := value.get("opencode_version"), str) and re.fullmatch(r"[0-9.]{1,32}", version):
        result["opencode_version"] = version
    if isinstance(names := value.get("abilities"), list):
        result["abilities"] = [_clean(name)[:_INPUT_LIMIT] for name in names if isinstance(name, str)]
    if isinstance(calls := value.get("calls"), dict):
        result["calls"] = {_clean(role)[:_INPUT_LIMIT]: count for role, count in calls.items()
                           if type(count) is int and _number(count) is not None}
    return result | numeric_metrics(value) | query_metrics(value)


def _source_steps(value: object) -> list[dict]:
    """Keep path details in the local trace only, outside the portable summary."""
    steps = []
    if isinstance(value, list):
        for row in value[:400]:
            if not isinstance(row, dict) or type(row.get("step")) is not int or _number(row["step"]) is None:
                continue
            step = {"step": row["step"]}
            for key, name, count, flag in (("expansion", "node", "depth", "used"),
                                           ("retrieval", "address", "tokens", "hit")):
                item = row.get(key)
                if (isinstance(item, dict) and isinstance(item.get(name), str) and type(item.get(flag)) is bool
                        and type(item.get(count)) is int and _number(item[count]) is not None):
                    step[key] = {name: _clean(item[name])[:_INPUT_LIMIT], count: item[count], flag: item[flag]}
            if len(step) > 1:
                steps.append(step)
    return steps


def _input_value(value: object) -> tuple[object, bool]:
    if isinstance(value, str):
        text = _clean(value)
        return text[:_INPUT_LIMIT], len(text) > _INPUT_LIMIT
    try:
        text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    except (ValueError, RecursionError):
        return "", True
    if len(text) > _INPUT_LIMIT:
        return _clean(text[:_INPUT_LIMIT]), True
    if (safe := _clean(text)) != text:
        return json.loads(safe), False
    return value, False


def _reviewed(event: dict) -> bool:
    return event["tool"] == "board" and event["input"].get("op") in ("verify", "refute")


@dataclass
class _Trace:
    first: list[dict] = field(default_factory=list)
    last: deque[dict] = field(default_factory=lambda: deque(maxlen=100))
    tool_events: dict[str, dict] = field(default_factory=dict)
    tools: Counter[str] = field(default_factory=Counter)
    abilities: Counter[str] = field(default_factory=Counter)
    usage: dict[str, int | float] = field(default_factory=dict)
    messages: set[str] = field(default_factory=set)
    total: int = 0
    errors: int = 0
    turns: int = 0
    steps: int = 0
    clipped: bool = False
    started: int | float | None = None
    finished: int | float | None = None
    result: dict = field(default_factory=dict)
    failed: bool | None = None
    startup_code: str | None = None
    scout_timeout_s: int | None = None
    sigterm: bool = False
    terminal_text: str = field(default="", repr=False)

    def failure_message(self, message: object) -> None:
        self.terminal_text = message.strip() if isinstance(message, str) else ""
        self.startup_code = _startup_code(message)
        self.sigterm = message == "Attempt stopped by SIGTERM"
        # Terminal messages only. A quoted error in a prompt or tool result is not evidence.
        match = re.fullmatch(r"OpenCode scout timed out after ([1-9][0-9]{0,4})s", self.terminal_text)
        self.scout_timeout_s = int(match[1]) if match else None

    def add(self, kind: str, **fields: object) -> dict:
        self.total += 1
        event = {"n": self.total, "kind": kind, **fields}
        (self.first if self.total <= 300 else self.last).append(event)
        return event

    def say(self, kind: str, value: object) -> None:
        if isinstance(value, str) and value:
            text = _clean(value)
            self.clipped |= len(text) > _TEXT_LIMIT
            self.add(kind, text=text[:_TEXT_LIMIT])

    def tool(self, name: object, ident: object, args: object) -> dict | None:
        prior = self.tool_events.get(ident) if isinstance(ident, str) else None
        if prior is None and (not isinstance(name, str) or not name):
            return None
        fields, clipped = {}, False
        if isinstance(args, dict):
            for key, value in args.items():
                public, truncated = _input_value(value)
                clipped |= truncated
                fields[_clean(key)[:_INPUT_LIMIT]] = public
        self.clipped |= clipped
        if prior is not None:
            if fields:
                reviewed = _reviewed(prior)
                prior.update(input=fields, clipped=prior["clipped"] or clipped)
                self.abilities["verify"] += int(_reviewed(prior)) - int(reviewed)
            return prior
        name = _clean(name)[:_INPUT_LIMIT]
        event = self.add("tool", tool=name, input=fields, result="", error=False, pending=True, clipped=clipped)
        self.tools[name] += 1
        if ability := _ABILITY.get(name):
            self.abilities[ability] += 1
        if _reviewed(event):
            self.abilities["verify"] += 1
        if isinstance(ident, str) and ident:
            self.tool_events[ident] = event
        return event

    def tool_result(self, event: dict | None, value: object, *, error: bool) -> None:
        if event is None:
            return
        text = _text(value)
        clipped = len(text) > _TEXT_LIMIT
        self.errors += int(error) - int(event["error"])
        self.clipped |= clipped
        event.update(result=text[:_TEXT_LIMIT], error=error, pending=False, clipped=event["clipped"] or clipped)

    def block(self, block: dict) -> None:
        kind = block.get("type")
        if kind == "text":
            self.say("say", block.get("text"))
        elif kind in ("thinking", "reasoning"):
            self.say("think", block.get("thinking", block.get("text")))
        elif kind == "tool_use":
            self.tool(block.get("name"), block.get("id"), block.get("input"))
        elif kind == "tool_result":
            ident = block.get("tool_use_id")
            event = self.tool_events.get(ident) if isinstance(ident, str) else None
            self.tool_result(event, block.get("content"), error=block.get("is_error") in (True, 1))

    def add_usage(self, fields: dict[str, int | float]) -> None:
        for key, value in fields.items():
            self.usage[key] = self.usage.get(key, 0) + value

    def cc_message(self, kind: str, message: dict) -> None:
        content = message.get("content")
        if kind == "assistant":
            ident = message.get("id")
            if not isinstance(ident, str) or ident not in self.messages:
                self.turns += 1
                self.add_usage(_cc_usage(message.get("usage")))
                if isinstance(ident, str):
                    self.messages.add(ident)
            if isinstance(content, str):
                self.say("say", content)
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and (kind == "assistant" or block.get("type") == "tool_result"):
                    self.block(block)

    def opencode(self, kind: object, part: dict) -> None:
        if kind in ("tool_use", "tool_result") or part.get("type") in ("tool", "tool_use", "tool_result"):
            state = part.get("state")
            state = state if isinstance(state, dict) else part
            ident = part.get("callID", part.get("tool_use_id", part.get("id")))
            event = self.tool(part.get("tool", part.get("name")), ident,
                              state.get("input", part.get("input")))
            status = state.get("status")
            error = status in ("error", "failed") or bool(state.get("error") or state.get("is_error"))
            if (error or status == "completed" or kind == "tool_result"
                    or status not in ("pending", "running") and state.keys() & {"output", "result"}):
                output = state.get("output", state.get("result", state.get("content")))
                detail = state.get("error")
                self.tool_result(event, detail if isinstance(detail, (str, dict)) and detail else output, error=error)
        elif kind in ("text", "reasoning", "thinking") or part.get("type") in ("text", "reasoning", "thinking"):
            self.say("say" if kind == "text" or part.get("type") == "text" else "think", part.get("text", part.get("thinking")))
        elif kind in ("step_finish", "step-finish") or part.get("type") == "step-finish":
            self.steps += 1
            if isinstance(part.get("ases"), dict):
                self.result["ases"] = part["ases"]
            usage = part.get("tokens")
            if isinstance(usage, dict):
                cache = usage.get("cache")
                values = {"input_tokens": usage.get("input"), "output_tokens": usage.get("output"),
                          "cached_tokens": cache.get("read") if isinstance(cache, dict) else None,
                          "cache_write_tokens": cache.get("write") if isinstance(cache, dict) else None}
                self.add_usage({key: n for key, value in values.items() if (n := _number(value)) is not None})
            if self.failed is None and part.get("reason") == "stop":
                self.failed = False

    def record(self, record: dict) -> None:
        kind = record.get("type")
        if (timestamp := _number(record.get("timestamp"))) is not None:
            self.started = timestamp if self.started is None else min(self.started, timestamp)
            self.finished = timestamp if self.finished is None else max(self.finished, timestamp)
        if kind == "result":
            self.failed = None
            self.result = record
            self.failure_message(record.get("result"))
        elif kind in ("assistant", "user") and isinstance(message := record.get("message"), dict):
            self.cc_message(kind, message)
        elif kind == "error":
            if self.result.get("type") == "result":
                self.result = {}
            self.failed = True
            error = record.get("error")
            data = error.get("data") if isinstance(error, dict) else None
            self.failure_message(data.get("message") if isinstance(data, dict) else None)
            if isinstance(record.get("ases"), dict):
                self.result["ases"] = record["ases"]
        elif isinstance(part := record.get("part"), dict):
            self.opencode(kind, part)
        else:
            self.block(record)

    def snapshot(self) -> dict:
        ases = _telemetry(value) if isinstance(value := self.result.get("ases"), dict) else None
        source_steps = _source_steps(value.get("source_steps")) if isinstance(value, dict) else []
        if ases and ases.get("splits", 0):
            self.abilities["recursive"] = ases["splits"]
        # Automatic opening requests aren't assistant tool events or main turns.
        abilities = self.abilities.copy()
        if ases and ases.get("opening_calls"):
            abilities["experts"] += ases["opening_calls"]
        if ases and ases.get("opening_evidence"):
            abilities["board"] += 1  # The batch is merged in one board operation.
        turns = _number(n) if type(n := self.result.get("num_turns")) is int else None
        millis = _number(self.result.get("duration_ms"))
        seconds = (millis / 1000 if millis is not None else
                   (self.finished - self.started) / 1000 if self.started is not None and self.finished is not None else None)
        failed = self.result.get("is_error")
        if type(failed) is not bool:
            subtype = self.result.get("subtype")
            failed = (False if subtype == "success" else True if isinstance(subtype, str) and subtype.startswith("error")
                      else self.failed)
        usage = self.usage | _cc_usage(self.result.get("usage"))
        details = {}
        if (api := _number(self.result.get("duration_api_ms"))) is not None:
            details["duration_api_ms"] = api
        if millis is not None and (api is not None or failed is True):
            details["duration_ms"] = millis
        if failed is True:
            details.update(_stop_details(self.terminal_text))
            if self.sigterm:
                details["sigterm"] = True
            if (self.scout_timeout_s and ases and ases.get("opencode") == "scout"
                    and ases.get("opencode_status") == "failed" and not ases.get("timed_out")):
                ases["scout_timeout_s"] = self.scout_timeout_s
            if self.result.get("subtype") in ("error_during_execution", "error_max_turns"):
                details["subtype"] = self.result["subtype"]
            if self.startup_code and not (turns or self.turns or self.steps or self.total or api
                                          or any(usage.values()) or any((ases or {}).get("calls", {}).values())):
                details["startup_code"] = self.startup_code
        input_total = (usage["input_tokens"] + usage.get("cached_tokens", 0) + usage.get("cache_write_tokens", 0)
                       if "input_tokens" in usage else None)
        return {"events": [*self.first, *self.last], "events_total": self.total,
                **({"source_steps": source_steps} if source_steps else {}),
                "clipped": self.clipped or self.total > 400,
                "summary": {"turns": turns if turns is not None else self.steps or self.turns or None,
                            "tools": dict(self.tools), "errors": self.errors, "total_input_tokens": input_total,
                            **{key: usage.get(key) for key in ("input_tokens", "output_tokens", "cached_tokens", "cache_write_tokens")},
                            "seconds": seconds, "failed": failed, **details,
                            "abilities": {key: value for key, value in abilities.items() if value > 0}, "ases": ases}}


def _cc_usage(value: object) -> dict[str, int | float]:
    if not isinstance(value, dict):
        return {}
    fields = {"input_tokens": value.get("input_tokens"), "output_tokens": value.get("output_tokens"),
              "cached_tokens": value.get("cache_read_input_tokens", value.get("cached_tokens")),
              "cache_write_tokens": value.get("cache_creation_input_tokens")}
    return {key: n for key, item in fields.items() if (n := _number(item)) is not None}


def parse_records(events: Iterable[dict]) -> dict:
    trace = _Trace()
    for record in events:
        trace.record(record)
    return trace.snapshot()


def terminal(events: Iterable[dict]) -> dict:
    """On-demand local view only. Do not store this text in the trace or diagnosis."""
    trace = _Trace()
    for record in events:
        if record.get("type") in ("result", "error"):
            trace.record(record)
    summary = trace.snapshot()["summary"]
    view = {key: summary[key] for key in ("failed", "subtype", "turns") if key in summary}
    if summary["failed"] is True and trace.terminal_text:
        text = SecretRedactor(None, credential_fields=True).text(_clean(trace.terminal_text))
        view.update(message=text[:600], clipped=len(text) > 600)
    return view


def parse(text: str) -> dict:
    return parse_records(records(text))
