"""Claude Code stream-json records consumed by the platform's opencode executor."""

import json
import time
from pathlib import Path
from uuid import uuid4

from ases.core.protocol import Action
from ases.eval_tools import ToolExchange
from ases.privacy import SecretRedactor


class EvalStream:
    def __init__(self, exchange: ToolExchange) -> None:
        self.exchange = exchange
        self.session = str(uuid4())
        self.started = time.monotonic()
        self.emitted_ids: set[str] = set()
        self.turns = 0
        self.pending = ""
        self.model = ""
        self.redact = SecretRedactor(None)

    def _line(self, kind: str, **fields) -> None:
        data = {"type": kind, "session_id": self.session, "uuid": str(uuid4()), **fields}
        print(json.dumps(self.redact.json(data), ensure_ascii=False), flush=True)

    def start(self, cwd: Path, model: str) -> None:
        self.model = model
        self._line("system", subtype="init", cwd=str(cwd), model=model, tools=list(self.exchange.actions))

    def _assistant(self, block: dict, reason: str) -> None:
        self._line("assistant", parent_tool_use_id=None, message={"id": "msg_" + uuid4().hex, "type": "message",
                   "role": "assistant", "model": self.model, "content": [block], "stop_reason": reason})

    def _tool_result(self, text: str, *, error: bool = False) -> None:
        block = {"type": "tool_result", "tool_use_id": self.pending, "content": text, "is_error": error}
        self._line("user", parent_tool_use_id=None, message={"role": "user", "content": [block]})
        self.pending = ""

    def _begin_tool(self, ident: str | None) -> None:
        while not ident or ident in self.emitted_ids:
            ident = "toolu_" + uuid4().hex
        self.emitted_ids.add(ident)
        self.pending = ident

    def opencode_tool(self, tool: str, ident: str, args: dict, result: str, error: bool) -> None:
        self._begin_tool(ident)
        self._assistant({"type": "tool_use", "id": self.pending, "name": tool, "input": args}, "tool_use")
        self._tool_result(result, error=error)

    def opencode_plan(self, text: str) -> None:
        self._assistant({"type": "text", "text": "OpenCode scout\n" + text}, "end_turn")

    def action(self, action: Action, result: str | None) -> None:
        if result is None:
            self.turns += 1
            if not self.exchange.call and action.action in {"done", "prose", "invalid"}:
                return
            self._begin_tool(self.exchange.call.get("id"))
            schema = self.exchange.tools.get(action.action)
            name = schema["function"]["name"] if schema else action.action
            self._assistant({"type": "tool_use", "id": self.pending, "name": name, "input": action.args}, "tool_use")
        elif self.pending:
            self._tool_result(result)

    def finish(self, text: str, totals: dict, *, ases: dict, error: bool = False, subtype: str | None = None) -> None:
        if self.pending:
            self._tool_result(text, error=True)
        if not error:
            self._assistant({"type": "text", "text": text}, "end_turn")
        self._line("result", subtype=subtype or ("error_during_execution" if error else "success"), is_error=error,
                   result=text, num_turns=self.turns, total_cost_usd=totals.get("cost_usd", 0),
                   duration_ms=round((time.monotonic() - self.started) * 1000),
                   duration_api_ms=round(totals.get("secs", 0) * 1000),
                   usage={"input_tokens": totals.get("cache_miss", 0) - totals.get("cache_write", 0),
                          "output_tokens": totals.get("completion_tokens", 0),
                          "cache_read_input_tokens": totals.get("cache_hit", 0),
                          "cache_creation_input_tokens": totals.get("cache_write", 0)}, ases=ases)
