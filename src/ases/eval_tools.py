"""Expose ASES edit actions as functions and keep one tool exchange for the next turn."""

import json
from time import monotonic
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from ases import tokens
from ases.abilities import ALL
from ases.core.edit_recovery import OUTPUT_LIMIT, REASONING_LIMIT, TOOL_LIMIT, EditRecovery, reply_category
from ases.core.edit_recovery import SUITE_COMMANDS as _SUITE_COMMANDS
from ases.gateway.chat import estimate_prompt
from ases.gateway.client import ChatResult, ContextOverflow, LLMError, ProxyClient, ReplyTruncated

MAX_OUTPUT = 16_384
RECOVERY_OUTPUT = 2 * MAX_OUTPUT
_REPLAY_RESULT = 512
_REPLAY_RESERVE = 4_000  # typical call and result; a larger call is handled by recomposing the prompt
_TRANSIENT = {408, 425, 429}
_CONTEXT_MARGIN = 1_000
_RESULT_CONTINUATION = "\n[Tool result truncated. The full result is in the latest Observation.]"


def _tool(name: str, description: str, required: list[str], **fields: str | dict) -> dict:
    properties = {key: {"type": value} if isinstance(value, str) else value for key, value in fields.items()}
    properties["scratchpad"] = {"type": "string", "description": "Updated plan and working notes for the next turn."}
    return {"type": "function", "function": {"name": name, "description": description, "parameters": {
        "type": "object", "properties": properties, "required": required, "additionalProperties": False}}}


_STRINGS = {"type": "array", "items": {"type": "string"}}
_GREP_SCOPE = {"anyOf": [{"type": "string"}, _STRINGS], "description": "File, directory, glob, or list of these."}
_CONSULT_ROUNDS = {"type": "array", "items": {"type": "object", "properties": {
    "scope": {"type": "string", "description": "Node or region ID, docs, config or code."},
    "ask": {"type": "string"}}, "required": ["scope", "ask"], "additionalProperties": False}}

TOOLS = {
    "read_file": _tool("Read", "Read numbered lines of a file in the checkout.", ["file"],
                       file="string", start_line="integer", end_line="integer"),
    "replace": _tool("Edit", "Replace one exact and unambiguous text match in a file.", ["file", "old", "new"],
                     file="string", old="string", new="string"),
    "create_file": _tool("Write", "Create a new text file. Use Edit for an existing file.", ["file", "content"],
                         file="string", content="string"),
    "list_files": _tool("LS", "List repository paths under an optional prefix.", [],
                        prefix="string", page="integer"),
    "grep": _tool("Grep", "Search repository text for a regular expression.", ["pattern"],
                  pattern="string", path=_GREP_SCOPE, exclude=_GREP_SCOPE, ignore_case="boolean",
                  output={"type": "string", "enum": ["lines", "files"]}, page="integer"),
    "bash": _tool("Bash", "Run a shell command in the checkout. Timeout defaults to 120 seconds, capped at 600.",
                  ["command"], command="string", timeout="number"),
    "read_symbol": _tool("read_symbol", "Read exact source, referenced constants and callees for a symbol.",
                         ["symbol"], symbol="string"),
    "callers": _tool("callers", "Find direct callers of a symbol.", ["symbol"], symbol="string"),
    "impact": _tool("impact", "Find transitive callers of a symbol.", ["symbol"], symbol="string"),
    "read": _tool("read", "Read original source at a file, line range, heading, symbol or key address.",
                  ["address"], address="string", page="integer"),
    "expand": _tool("expand", "Browse children and source addresses of a node shown in the map.",
                    ["node"], node="string", page="integer"),
    "ask_region": _tool("ask_region", "Ask a read-only expert about a region. Verify findings against the source.",
                        ["region", "question"], region={"type": "string", "description": "Region ID from the map."},
                        question="string"),
    "consult": _tool("consult", "Pass findings between expert rounds. Omit rounds for a cross-repository audit.",
                     ["question"], question="string", rounds=_CONSULT_ROUNDS),
    "board": _tool("board", "Query the shared board, add a claim, or verify or refute a claim after reading its evidence.",
                   ["op"], op={"type": "string", "enum": ["query", "note", "verify", "refute"]}, filter="string",
                   page="integer", id="string", reason="string", text="string", addresses=_STRINGS,
                   item="string", polarity={"type": "string", "enum": ["positive", "negative"]}),
    "done": _tool("done", "Finish the task with a short summary of changes and verification.",
                  ["summary"], summary="string"),
}
ACTIONS = {schema["function"]["name"]: action for action, schema in TOOLS.items()}
# Offer only direct, repository-wide commands on the scheduled turn. The
# usual Bash handler and post-run verification remain authoritative.
_SUITE_BASH = _tool("Bash", "Run the project's full local test suite in the checkout root.",
                    ["command"], command={"type": "string", "enum": list(_SUITE_COMMANDS)}, timeout="number")
_LIST_REGIONS = _tool("list_regions", "List the files and region IDs on one page of the repository directory.",
                      [], page="integer")
_TOOL_ABILITIES = {"ask_region": "experts", "consult": "consult", "board": "board", "expand": "overview",
                   "read_symbol": "map", "callers": "map", "impact": "map", "read": "knowledge"}


def tools_for(abilities: Sequence[str]) -> dict[str, dict]:
    if tuple(abilities) == ALL:
        return TOOLS
    selected = {action: schema for action, schema in TOOLS.items()
                if action not in _TOOL_ABILITIES or _TOOL_ABILITIES[action] in abilities}
    if "map" in abilities and "overview" not in abilities:
        selected["list_regions"] = _LIST_REGIONS
    if "experts" in abilities and "recursive" not in abilities:
        schema = selected["ask_region"]
        selected["ask_region"] = {**schema, "function": {**schema["function"], "description":
            "Ask a read-only expert about a region. Large regions may be covered only in part. Check the original source."}}
    if "verify" not in abilities and "board" in selected:
        selected["board"] = _tool("board", "Query the shared board or add a claim.", ["op"],
                                  op={"type": "string", "enum": ["query", "note"]}, filter="string",
                                  page="integer", id="string", reason="string", text="string", addresses=_STRINGS,
                                  item="string", polarity={"type": "string", "enum": ["positive", "negative"]})
    if "consult" in selected and "overview" not in abilities:
        scope = "Region ID, docs, config or code." if "knowledge" in abilities else "Code region ID or code."
        rounds = {**_CONSULT_ROUNDS, "items": {**_CONSULT_ROUNDS["items"], "properties": {
            **_CONSULT_ROUNDS["items"]["properties"], "scope": {"type": "string", "description": scope}}}}
        selected["consult"] = _tool("consult", "Pass findings between expert rounds.",
                                    ["question"], question="string", rounds=rounds)
    return selected


def prompt_window(context_window: int, tools: Mapping[str, dict] = TOOLS) -> int:
    """Reserve output, schemas, request framing and a bounded budget for recent tool history."""
    available = context_window - MAX_OUTPUT
    replay = min(_REPLAY_RESERVE, available // 4)
    return available - replay - estimate_prompt({"tools": list(tools.values())}) - _CONTEXT_MARGIN


def _skipped(count: int) -> str:
    return f"\n{count} additional tool call(s) were not run. Call one function per turn." if count else ""


@dataclass
class ToolExchange:
    run_id: str
    call: dict = field(default_factory=dict)
    assistant: dict = field(default_factory=dict)
    previous: list[dict] = field(default_factory=list)
    skipped_calls: int = 0
    tools: Mapping[str, dict] = field(default_factory=lambda: TOOLS)
    recovery: EditRecovery = field(default_factory=EditRecovery)

    @property
    def actions(self) -> dict[str, str]:
        return {schema["function"]["name"]: action for action, schema in self.tools.items()}

    @property
    def notice(self) -> str:
        return _skipped(self.skipped_calls)

    def observed(self, result: str) -> None:
        if self.call:
            notice = self.notice
            content = tokens.truncate_to(result, _REPLAY_RESULT - tokens.estimate(notice),
                                         marker=_RESULT_CONTINUATION) + notice
            self.previous = [self.assistant, {"role": "tool", "tool_call_id": self.call["id"], "content": content}]
            self.call = {}
            self.assistant = {}
            self.skipped_calls = 0
        elif self.recovery.verify_now:
            # A scheduled rerun has no model call. Do not replay the preceding
            # edit after the newer shell receipt in the observations.
            self.previous = []


def _invalid(reason: str) -> ChatResult:
    return ChatResult(json.dumps({"action": "invalid", "args": {"error": reason}}))


def _first_call(call: object, actions: Mapping[str, str] = ACTIONS) -> tuple[str, str, dict]:
    if not isinstance(call, dict):
        raise ValueError("Expected a tool call with a function and ID")
    function, ident = call.get("function"), call.get("id")
    if not isinstance(ident, str) or not ident.strip():
        raise ValueError("Tool call is missing an ID")
    if not isinstance(function, dict):
        raise ValueError("Tool call is missing a function")
    name, arguments = function.get("name"), function.get("arguments")
    if not isinstance(name, str) or name not in actions:
        raise ValueError("Unknown tool name")
    if not isinstance(arguments, str):
        raise ValueError("Tool arguments must be a JSON object")
    try:
        args = json.loads(arguments)
    except (ValueError, RecursionError):
        raise ValueError("Malformed or truncated JSON in tool arguments") from None
    if not isinstance(args, dict):
        raise ValueError("Tool arguments must be a JSON object")
    return ident, name, args


class EvalToolClient(ProxyClient):
    def __init__(self, *, exchange: ToolExchange, context_window: int, model: str, port: int, timeout_s: float,
                 recovery_output: int = MAX_OUTPUT, adaptive_thinking: bool = False):
        super().__init__(model=model, port=port, timeout_s=timeout_s)
        self.exchange = exchange
        self.actions = exchange.actions
        self.context_window = context_window
        self.recovery_output = min(recovery_output, RECOVERY_OUTPUT)
        self.adaptive_thinking = adaptive_thinking

    def complete(self, body: dict, *, run_id: str, window: int) -> ChatResult:
        # Use the same serialized estimate as the gateway so it never clips the output allowance.
        if estimate_prompt(body) + body.get("max_tokens", MAX_OUTPUT) > self.context_window:
            raise ContextOverflow("Task, tools and replay exceed the available context window")
        return super().complete(body, run_id=run_id, window=self.context_window)

    def _expert_chat(self, messages: list[dict], *, run_id: str, window: int,
                     json_mode: bool, temperature: float) -> ChatResult:
        for attempt in range(2):
            try:
                reply = super().chat(messages, run_id=run_id, window=window, max_tokens=MAX_OUTPUT,
                                     json_mode=json_mode, temperature=temperature)
                if reply.raw["choices"][0].get("finish_reason") == "length":
                    raise ReplyTruncated()
                return reply
            except LLMError as exc:
                # Retry the other 5xx responses once. The local gateway handles 502/503/504.
                if attempt or exc.status is None or not 500 <= exc.status < 600 or exc.status in {502, 503, 504}:
                    raise

    def _main_completion(self, body: dict, *, run_id: str, window: int) -> ChatResult:
        recovery = self.exchange.recovery
        # A usable action clears the streak. Repeated reasoning-only stops can
        # still occur when full history returns, so cover both existing windows.
        if (self.adaptive_thinking and recovery.reasoning_cutoffs >= 2
                and (recovery.recent_limit or recovery.after_focus_left)
                and not recovery.verify_now and not recovery.done_only and body["max_tokens"] == MAX_OUTPUT):
            try:
                return self.complete({**body, "thinking": {"type": "disabled"}}, run_id=run_id, window=window)
            except ReplyTruncated as exc:
                # Some compatible endpoints silently ignore extra fields.
                # Account for this cutoff normally without replaying a completion.
                if exc.reasoning_only:
                    self.adaptive_thinking = False
                raise
            except LLMError as exc:
                # A malformed success response or a transient error must not
                # pin later turns to an incompatible option either.
                self.adaptive_thinking = False
                if exc.status not in (400, 422):
                    raise
                # One compatibility retry, through the same metered gateway.
                return self.complete(body, run_id=run_id, window=window)
        return self.complete(body, run_id=run_id, window=window)

    def chat(self, messages: list[dict], *, run_id: str, window: int, max_tokens: int = 1500,
             json_mode: bool = False, temperature: float = 0.0) -> ChatResult:
        if run_id != self.exchange.run_id:
            return self._expert_chat(messages, run_id=run_id, window=window,
                                     json_mode=json_mode, temperature=temperature)
        recovery = self.exchange.recovery
        verify_now = recovery.verify_now and "bash" in self.exchange.tools
        # Narrow a single model turn, keeping the normal tool exchange, limits
        # and execution path. Failure or truncation cannot pin the model here.
        if recovery.done_only:
            tools, actions = [self.exchange.tools["done"]], {"done": "done"}
        elif verify_now:
            tools, actions = [_SUITE_BASH], {"Bash": "bash"}
            recovery.checkpoints[-1].bash_only = True
        else:
            tools, actions = list(self.exchange.tools.values()), self.actions
        # _compose already includes the observation. During verification keep
        # the checkpoint as the final message, not a replay of e.g. Read/Edit
        # that is unavailable in this request's tool schema.
        request_messages = list(messages) if verify_now else [*messages, *self.exchange.previous]
        body = {"model": self.model, "messages": request_messages, "tools": tools,
                "parallel_tool_calls": False, "max_tokens": MAX_OUTPUT, "temperature": temperature, "stream": False}
        # The next ordinary main turn consumes the retry. Never exceed the
        # provider's declared output limit or the remaining context window.
        if (not recovery.extended_output and not recovery.closing and recovery.streak[-1:] == ["reasoning_limit"]
                and self.recovery_output > MAX_OUTPUT):
            room = self.context_window - estimate_prompt(body) - _CONTEXT_MARGIN
            if room > MAX_OUTPUT:
                body["max_tokens"] = recovery.extended_output = min(self.recovery_output, room)
        started = monotonic()
        try:
            result = self._main_completion(body, run_id=run_id, window=window)
            # ProxyClient catches length stops with no visible text. A partial
            # completion can also contain prose and even a parseable tool call.
            choice = result.raw["choices"][0]
            if choice.get("finish_reason") == "length":
                raise ReplyTruncated.from_choice(choice, result.usage)
        except LLMError as exc:
            self.exchange.previous = []
            if isinstance(exc, ReplyTruncated):
                if exc.reasoning_only:
                    recovery.reasoning_wait_ms += round((monotonic() - started) * 1000)
                    if exc.output_tokens > 0:
                        recovery.reasoning_output += exc.output_tokens
                        recovery.metered_cutoffs += 1
                reason = REASONING_LIMIT if exc.reasoning_only else TOOL_LIMIT if exc.has_tool_call else OUTPUT_LIMIT
                recovery.length_stop = reply_category(reason)
                return _invalid(reason)
            if body["max_tokens"] > MAX_OUTPUT and exc.status in (400, 422):
                return _invalid("The gateway rejected the extended output request. Return to the normal allowance")
            if exc.status is None:
                return _invalid(str(exc))
            if exc.status in _TRANSIENT or 500 <= exc.status < 600:
                return _invalid(f"The upstream model gateway returned HTTP {exc.status}. Retry the previous action")
            raise
        self.exchange.previous = []
        message = result.raw["choices"][0].get("message")
        if not isinstance(message, dict):
            return _invalid("Invalid chat completion message")
        calls = message.get("tool_calls")
        if calls is None or calls == []:
            if recovery.done_only:
                return _invalid("Call done with an honest summary of changes and outstanding issues")
            if verify_now:
                recovery.checkpoints[-1].outcome = "no_tool_call"
                return _invalid("Use Bash to run the full local suite")
            return result
        if not isinstance(calls, list):
            return _invalid("Expected a list of tool calls")
        skipped = len(calls) - 1
        try:
            ident, name, args = _first_call(calls[0], actions)
            if verify_now and args.get("command") not in _SUITE_COMMANDS:
                recovery.checkpoints[-1].outcome = "command_rejected"
                raise ValueError("Verification requires a listed full-suite command. No shell command ran")
            if recovery.done_only and (not isinstance(args.get("summary"), str) or not args["summary"].strip()):
                raise ValueError("Provide a nonempty summary for done")
            if (name == "board" and self.exchange.tools["board"] is not TOOLS["board"]
                    and args.get("op") in ("verify", "refute")):
                raise ValueError("Board review is disabled for this run")
        except ValueError as exc:
            return _invalid(str(exc) + _skipped(skipped))
        try:
            arguments = json.dumps(args, ensure_ascii=False, allow_nan=False)
            result.text = json.dumps({"action": self.actions[name], "scratchpad": args.pop("scratchpad", ""), "args": args})
        except (ValueError, RecursionError):
            return _invalid("Malformed or truncated JSON in tool arguments" + _skipped(skipped))
        self.exchange.call = {"type": "function", "id": ident, "function": {"name": name, "arguments": arguments}}
        content = message.get("content")
        self.exchange.assistant = {"role": "assistant", "content": content if isinstance(content, str) else None,
                                   "tool_calls": [self.exchange.call]}
        if isinstance(reasoning := message.get("reasoning_content"), str):
            self.exchange.assistant["reasoning_content"] = reasoning
        self.exchange.skipped_calls = skipped
        return result
