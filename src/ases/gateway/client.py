"""Minimal OpenAI-compatible chat client. All direct LLM calls go through the metering proxy.

`ProxyClient` talks to the local gateway (`/r/<run_id>/w/<window>/v1/chat/completions`);
`FakeClient` is the scripted test double used by every unit test.
"""
from __future__ import annotations

import json
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Callable, Protocol

from ases import config
from ases.gateway.output import CALL, PRODUCER_HEADER, REQUEST_HEADER
from ases.gateway.chat import (REPLY_TRUNCATED_HINT, budget_error, completion_from_sse, json_object,
                               response_usage, strip_thinking, token_count)


class ContextOverflow(RuntimeError):
    """The gateway rejected a request whose prompt exceeded the window."""


class BudgetExhausted(RuntimeError):
    """The gateway refused a request because the experiment budget is spent."""


class LLMError(RuntimeError):
    status: int | None = None


class ReasoningOverflow(LLMError):
    """The gateway stopped a completion at the reasoning limit."""

    status = 422


class ReplyTruncated(LLMError):
    """The completion used its output allowance before producing an answer."""

    def __init__(self, *, reasoning_only: bool = False, has_tool_call: bool = False, output_tokens: int = 0) -> None:
        super().__init__(REPLY_TRUNCATED_HINT)
        self.reasoning_only = reasoning_only
        self.has_tool_call = has_tool_call
        self.output_tokens = output_tokens

    @classmethod
    def from_choice(cls, choice: dict, usage: object) -> "ReplyTruncated":
        message = choice.get("message") or choice.get("delta") or {}
        tool = isinstance(message, dict) and bool(message.get("tool_calls") or message.get("function_call"))
        count = (token_count(usage, "completion_tokens") or token_count(usage, "output_tokens")) if isinstance(usage, dict) else 0
        return cls(reasoning_only=_reasoning_only(choice, usage), has_tool_call=tool, output_tokens=count)


def _reasoning_only(choice: dict, usage: object) -> bool:
    """Keep only the stop category. A partial function call is a different failure."""
    message = choice.get("message") or choice.get("delta") or {}
    if not isinstance(message, dict) or message.get("tool_calls") or message.get("function_call"):
        return False
    if isinstance(content := message.get("content"), str) and strip_thinking(content).strip():
        return False
    if isinstance(value := message.get("reasoning_content"), str) and value.strip():
        return True
    if isinstance(usage, dict):
        total = token_count(usage, "completion_tokens") or token_count(usage, "output_tokens")
        for key in ("completion_tokens_details", "output_tokens_details"):
            details = usage.get(key)
            if total and isinstance(details, dict) and token_count(details, "reasoning_tokens") == total:
                return True
    return False


@dataclass
class ChatResult:
    text: str
    usage: dict = field(default_factory=dict)
    raw: dict = field(default_factory=dict)


class LLMClient(Protocol):
    def chat(self, messages: list[dict], *, run_id: str, window: int, max_tokens: int = 1500,
             json_mode: bool = False, temperature: float = 0.0) -> ChatResult: ...


def gateway_base_url(run_id: str, window: int, port: int | None = None) -> str:
    """Base URL (ending in /v1) that routes calls for `run_id` under a hard `window` cap."""
    port = port or config.PROXY_PORT
    safe = "".join(c if c.isalnum() or c in "-_." else "_" for c in run_id)
    return f"http://127.0.0.1:{port}/r/{safe}/w/{int(window)}/v1"


class ProxyClient:
    def __init__(self, model: str | None = None, port: int | None = None, timeout_s: float = 300):
        self.model = model or config.MODEL
        self.port = port
        self.timeout_s = timeout_s
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def chat(self, messages: list[dict], *, run_id: str, window: int, max_tokens: int = 1500,
             json_mode: bool = False, temperature: float = 0.0) -> ChatResult:
        body: dict = {"model": self.model, "messages": messages, "max_tokens": max_tokens,
                      "temperature": temperature, "stream": False}
        if json_mode:
            body["response_format"] = {"type": "json_object"}
        return self.complete(body, run_id=run_id, window=window)

    def complete(self, body: dict, *, run_id: str, window: int) -> ChatResult:
        """Return a decoded response, including any tool calls in the original message."""
        payload = self.request(body, run_id=run_id, window=window)
        raw = json_object(payload)
        if not raw and payload.lstrip().startswith(b"data:"):
            raw = completion_from_sse(payload, response_usage(payload))
        choices = raw.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise LLMError("Invalid chat completion response")
        choice = choices[0]
        message = choice.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        text = strip_thinking(content) if isinstance(content, str) else ""
        if not text.strip() and choice.get("finish_reason") == "length":
            raise ReplyTruncated.from_choice(choice, raw.get("usage"))
        return ChatResult(text=text, usage=raw.get("usage") or {}, raw=raw)

    def request(self, body: dict, *, run_id: str, window: int) -> bytes:
        """Send a chat request through the gateway and return its JSON or SSE body."""
        url = gateway_base_url(run_id, window, self.port) + "/chat/completions"
        req = urllib.request.Request(url, data=json.dumps({"model": self.model, **body}).encode(), method="POST",
                                     headers={"Content-Type": "application/json",
                                              "Authorization": "Bearer dummy"})
        if call := CALL.get():
            req.add_header(REQUEST_HEADER, call[0])
            req.add_header(PRODUCER_HEADER, call[1])
        try:
            with self._opener.open(req, timeout=self.timeout_s) as resp:
                return resp.read()
        except urllib.error.HTTPError as exc:
            with exc:
                data = exc.read()
            payload = data.decode(errors="replace")
            error = json_object(data).get("error")
            code = error.get("code") if isinstance(error, dict) else None
            if exc.code == 422 and code == "reasoning_overflow":
                raise ReasoningOverflow("reasoning_overflow") from None
            if exc.code == 400 and code == "context_length_exceeded":
                raise ContextOverflow(payload) from None
            if budget_error(exc.code, data):
                raise BudgetExhausted(payload) from None
            error = LLMError(f"HTTP {exc.code}: {payload[:500]}")
            error.status = exc.code
            raise error from None


Responder = Callable[[list[dict]], str]


class FakeClient:
    """Scripted client for tests: returns queued replies (or calls a responder) and records calls."""

    def __init__(self, replies: list[str] | None = None, responder: Responder | None = None):
        self.replies = list(replies or [])
        self.responder = responder
        self.calls: list[dict] = []

    def chat(self, messages: list[dict], *, run_id: str, window: int, max_tokens: int = 1500,
             json_mode: bool = False, temperature: float = 0.0) -> ChatResult:
        self.calls.append({"messages": messages, "run_id": run_id, "window": window,
                           "max_tokens": max_tokens, "json_mode": json_mode})
        if self.responder is not None:
            text = self.responder(messages)
        elif self.replies:
            text = self.replies.pop(0)
        else:
            raise LLMError("FakeClient has no reply queued")
        prompt_chars = sum(len(str(m.get("content", ""))) for m in messages)
        return ChatResult(text=text, usage={"prompt_tokens": prompt_chars // 3,
                                            "completion_tokens": len(text) // 3})
