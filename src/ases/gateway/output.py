"""Meter one OpenAI-compatible response, before any bytes are delivered to the caller."""

from __future__ import annotations

import json
import os
import re
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterator
from uuid import uuid4

from ases import tokens
from ases.context import Archive, ContextAddress, ContextSegment, digest, references, safe_text
from ases.gateway.chat import json_object, response_objects, token_count
from ases.privacy import SecretRedactor

CHUNK = 768
REQUEST_HEADER = "X-ASES-Request"
PRODUCER_HEADER = "X-ASES-Producer"
CALL: ContextVar[tuple[str, str] | None] = ContextVar("ases_call", default=None)
ACTIVE: ContextVar[OutputMeter | None] = ContextVar("ases_output", default=None)


@contextmanager
def call_scope(producer: str) -> Iterator[str]:
    """Thread/task-local correlation. Do not mutate shared clients in parallel sweeps."""
    request_id = uuid4().hex
    token = CALL.set((request_id, re.sub(r"[^a-zA-Z0-9:_.-]", "_", producer)[:96]))
    try:
        yield request_id
    finally:
        CALL.reset(token)


def reasoning_limit(*, expert: bool = False) -> int:
    # Main edit recovery can intentionally raise the next output allowance to 32K.
    default = 8192 if expert else 32768
    try:
        return max(0, int(os.environ.get("ASES_REASONING_LIMIT", str(default))))
    except ValueError:
        return default


def expert_call(run_id: str) -> bool:
    return run_id.endswith((".expert", ".consult", ".lead"))


@dataclass
class _Channel:
    fragments: list[str] = field(default_factory=list)
    chars: int = 0
    cjk: int = 0

    def add(self, text: str) -> None:
        if text:
            self.fragments.append(text)
            self.chars += len(text)
            self.cjk += tokens.cjk_count(text)

    @property
    def count(self) -> int:
        return tokens.estimate_counts(self.chars, self.cjk)


@dataclass
class _Choice:
    think: _Channel = field(default_factory=_Channel)
    out: _Channel = field(default_factory=_Channel)
    pending: str = ""
    mode: str = "start"

    def content(self, fragment: str) -> None:
        """Match strip_thinking even when either inline tag spans multiple deltas."""
        text = self.pending + fragment
        self.pending = ""
        if self.mode == "start":
            stripped = text.lstrip()
            if len(stripped) < 7 and "<think>".startswith(stripped.lower()):
                self.pending = text
                return
            if stripped[:7].lower() == "<think>":
                self.mode, text = "think", stripped[7:]
            else:
                self.mode = "out"
        if self.mode == "think":
            end = text.lower().find("</think>")
            if end < 0:
                # Retain only a possible closing marker, count all other characters immediately.
                n = next((n for n in range(min(7, len(text)), 0, -1)
                          if "</think>".startswith(text[-n:].lower())), 0)
                self.think.add(text[:len(text) - n])
                self.pending = text[len(text) - n:]
                return
            self.think.add(text[:end])
            self.mode, text = "out", text[end + 8:]
        self.out.add(text)


class OutputMeter:
    def __init__(self, limit: int, *, expert: bool = False) -> None:
        self.limit = limit
        self.expert = expert
        self.choices: dict[int, _Choice] = {}
        self.reported = 0
        self.incremental = False
        self.interrupted = False
        self.usage: dict = {}
        self.finished = False

    @property
    def reasoning(self) -> int:
        return max(self.reported, sum(c.think.count for c in self.choices.values()))

    @property
    def visible(self) -> int:
        return sum(c.out.count for c in self.choices.values())

    @property
    def overflow(self) -> bool:
        return bool(self.limit and self.reasoning > self.limit)

    def feed(self, event: dict) -> None:
        if isinstance(usage := event.get("usage"), dict):
            self.usage = usage
            for field in ("completion_tokens_details", "output_tokens_details"):
                if isinstance(details := usage.get(field), dict):
                    self.reported = max(self.reported, token_count(details, "reasoning_tokens"))
        items = event.get("choices")
        if not isinstance(items, list):
            return
        for i, item in enumerate(items):
            if not isinstance(item, dict) or type(index := item.get("index", i)) is not int:
                continue
            if item.get("finish_reason"):
                self.finished = True
            msg = item.get("delta", item.get("message"))
            if not isinstance(msg, dict):
                continue
            choice = self.choices.setdefault(index, _Choice())
            for name in ("reasoning_content", "reasoning"):
                if isinstance(text := msg.get(name), str):
                    choice.think.add(text)
            if isinstance(text := msg.get("content"), str):
                choice.content(text)
            calls = msg.get("tool_calls")
            if isinstance(calls, list):
                for call in calls:
                    if isinstance(call, dict) and isinstance(fn := call.get("function"), dict):
                        for key in ("name", "arguments"):
                            if isinstance(value := fn.get(key), str):
                                choice.out.add(value)

    def read_sse(self, response) -> bytes:
        """Buffer downstream until admission. Stop on the very event crossing the threshold."""
        data = bytearray()
        try:
            while line := response.readline():
                data.extend(line)
                if line.lstrip().startswith(b"data:"):
                    self.incremental = True
                    event = line.lstrip()[5:].strip()
                    if event == b"[DONE]":
                        self.finished = True
                    else:
                        self.feed(json_object(event))
                    if self.overflow:
                        break
            if self.incremental and not (self.overflow or self.finished or self.usage):
                self.interrupted = True
        except Exception:
            self.interrupted = bool(data)
            raise
        return bytes(data)

    def finish(self, payload: bytes) -> None:
        if not self.incremental:
            for event in response_objects(payload):
                self.feed(event)
        for c in self.choices.values():
            (c.think if c.mode == "think" else c.out).add(c.pending)
            c.pending = ""

    def manifest(self, root: Path, redact: SecretRedactor, request: dict, run_id: str,
                 producer: str, *, partial: bool) -> dict:
        archive = Archive(root, redact.text)
        safe_run = re.sub(r"[^a-zA-Z0-9_.-]", "_", redact.text(run_id))[:96]
        producer = redact.text(producer)
        refs = references(safe_text(redact.text("\n".join(
            str(m.get("content", "")) for m in request.get("messages") or [] if isinstance(m, dict)))))[:32]
        chunks = []
        # Redact the concatenation before splitting, including literals cut short by cancellation.
        for index, choice in sorted(self.choices.items()):
            for kind, channel in (("think", choice.think), ("out", choice.out)):
                raw = "".join(channel.fragments).encode("utf-8", errors="replace")
                safe = safe_text(redact.bytes(raw, truncated=partial).decode("utf-8"))
                offset = 0
                while offset < len(safe):
                    part = tokens.truncate_to(safe[offset:offset + int(CHUNK * max(1.2, tokens.CHARS_PER_TOKEN)) + 1],
                                              CHUNK, marker="")
                    address = ContextAddress(kind, f"{safe_run}.{archive.id}.{len(chunks)}")
                    segment = ContextSegment(address, part, producer, refs, visibility="audit")
                    archive.append(segment, partial=partial, choice=index, lifecycle="archived")
                    chunks.append({"address": str(address), "tokens": segment.tokens, "hash": segment.hash,
                                   "choice": index, "kind": kind})
                    offset += len(part)
        return {"archive_id": archive.id if chunks else None, "archive_failed": archive.failed,
                "tools": tool_manifest(request),
                "producer": producer, "refs": list(map(str, refs)), "chunks": chunks, "partial": partial,
                "reasoning_tokens": self.reasoning, "reported_reasoning_tokens": self.reported,
                "visible_tokens": self.visible, "reasoning_limit": self.limit, "incremental": self.incremental,
                "reasoning_overflow": self.overflow, "interrupted": self.interrupted}


def tool_manifest(request: dict) -> list[dict]:
    result = []
    tools = request.get("tools")
    for i, spec in enumerate(tools if isinstance(tools, list) else []):
        if not isinstance(spec, dict):
            continue
        function = spec.get("function")
        name = function.get("name") if isinstance(function, dict) else None
        if not isinstance(name, str) or not re.fullmatch(r"[a-zA-Z0-9_.-]{1,96}", name):
            name = str(i)
        text = json.dumps(spec, ensure_ascii=False, separators=(",", ":"))
        address = ContextAddress("tool", f"{name}@{digest(text)[:16]}")
        result.append({"address": str(address), "tokens": tokens.estimate(text)})
    return result


def prefix_manifest(request: dict) -> dict:
    """Fingerprint only stable, ordered inputs, excluding the changing tail of the conversation."""
    messages = request.get("messages")
    stable = []
    if isinstance(messages, list):
        for message in messages:
            if not isinstance(message, dict) or message.get("role") not in {"system", "developer"}:
                break
            stable.append(message)
    prefix = {"model": request.get("model"), "messages": stable, "tools": request.get("tools", [])}
    encoded = json.dumps(prefix, ensure_ascii=False, separators=(",", ":"))
    return {"address": str(ContextAddress("cache", digest(encoded))), "tokens": tokens.estimate(encoded)}
