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


class ContextOverflow(RuntimeError):
    """The gateway rejected a request whose prompt exceeded the window."""


class BudgetExhausted(RuntimeError):
    """The gateway refused a request because the experiment budget is spent."""


class LLMError(RuntimeError):
    pass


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

    def chat(self, messages: list[dict], *, run_id: str, window: int, max_tokens: int = 1500,
             json_mode: bool = False, temperature: float = 0.0) -> ChatResult:
        body: dict = {"model": self.model, "messages": messages, "max_tokens": max_tokens,
                      "temperature": temperature, "stream": False}
        if json_mode:
            body["response_format"] = {"type": "json_object"}
        url = gateway_base_url(run_id, window, self.port) + "/chat/completions"
        req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                     headers={"Content-Type": "application/json",
                                              "Authorization": "Bearer dummy"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
                raw = json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            payload = exc.read().decode(errors="replace")
            if exc.code == 400 and "context_length_exceeded" in payload:
                raise ContextOverflow(payload) from exc
            if exc.code == 429 and "budget" in payload:
                raise BudgetExhausted(payload) from exc
            raise LLMError(f"HTTP {exc.code}: {payload[:500]}") from exc
        choice = (raw.get("choices") or [{}])[0]
        text = (choice.get("message") or {}).get("content") or ""
        return ChatResult(text=text, usage=raw.get("usage") or {}, raw=raw)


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
