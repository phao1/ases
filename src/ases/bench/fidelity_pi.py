"""Recover delivered source ranges and assistant mentions from Pi logs."""

from __future__ import annotations

import json
import ntpath
import posixpath
import re
import tarfile
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath, PureWindowsPath

from ases import tokens
from ases.bench.schema import RunResult
from ases.core.handoff import Address

_ROUTE = re.compile(rb'"baseUrl"\s*:\s*"[^"]*/r/([\w.-]+)/w/\d+/v1(?:/[^"]*)?"')
_TYPE = re.compile(rb'^\s*\{\s*"type"\s*:\s*"([^"]+)"')
_EVENTS = {b"session", b"message", b"message_end", b"turn_end", b"agent_end",
           b"tool_execution_start", b"tool_execution_end"}
_GREP_LINE = re.compile(r"^(.+?)([:\-])([1-9]\d*)\2")
_FOOTER = re.compile(r"\n+(?=\[(?:Showing lines |\d+ more lines in file|window-guard:|"
                     r"Output truncated|First line exceeds))", re.I)
_SHOWN = re.compile(r"\[Showing lines (\d+)-(\d+) ")


def _text(content: object) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    return "".join(part["text"] for part in content if isinstance(part, dict)
                   and part.get("type") == "text" and isinstance(part.get("text"), str))


def _relative(path: str, cwd: str) -> str | None:
    windows = PureWindowsPath(ntpath.normpath(path))
    if windows.drive:
        root = PureWindowsPath(cwd)
        return windows.relative_to(root).as_posix() if windows.is_absolute() and windows.is_relative_to(root) else None
    if PureWindowsPath(cwd).drive:
        path = path.replace("\\", "/")
    path = posixpath.normpath(path)
    if path.startswith("/"):
        for root in dict.fromkeys((cwd.rstrip("/"), "/work")):
            if root and (path == root or path.startswith(root + "/")):
                return posixpath.relpath(path, root)
        return None
    if path == ".." or path.startswith("../"):
        return None
    return path


def _tool_addresses(tool: str, args: dict, output: str, cwd: str) -> tuple[Address, ...]:
    path = _relative(str(args.get("path", ".")), cwd)
    if path is None or not output.strip():
        return ()
    footer = _FOOTER.search(output)
    body = output[:footer.start()] if footer else output
    if tool == "read" and path != ".":
        bounds = _SHOWN.search(output[footer.end():]) if footer else None
        try:
            start = max(1, int(bounds[1] if bounds else args.get("offset", 1)))
            length = len(body.splitlines())
            if args.get("limit") is not None:
                length = min(length, int(args["limit"]))
        except (TypeError, ValueError, OverflowError):
            return ()
        if footer and output[footer.end():].lower().startswith("[window-guard:") and not body.endswith("\n"):
            length -= 1
        if bounds:
            length = min(length, int(bounds[2]) - start + 1)
        if length > 0:
            return (Address(path, start, start + length - 1),)
    elif tool == "grep":
        addresses = []
        for line in body.splitlines():
            if (match := _GREP_LINE.match(line)) is None:
                continue
            reported = _relative(match[1], cwd)
            if not reported or reported == ".":
                continue
            if (not match[1].startswith("/") and not PureWindowsPath(match[1]).anchor and path != "."
                    and reported != path and not reported.startswith(path + "/")):
                # Pi prints paths relative to the search root (or the basename of a searched file).
                reported = path if PurePosixPath(path).name == reported else posixpath.join(path, reported)
            number = int(match[3])
            addresses.append(Address(reported, number, number))
        return tuple(addresses)
    return ()


@dataclass(frozen=True)
class PiSourceStep:
    tool: str
    addresses: tuple[Address, ...]
    tokens: int = 0


@dataclass(frozen=True)
class PiTranscript:
    run_id: str
    directory: str
    started_at: float
    addresses: frozenset[Address]
    assistant: tuple[str, ...]
    final_text: str
    source_steps: tuple[PiSourceStep, ...] = ()


def match_transcript(transcripts: Iterable[PiTranscript], row: RunResult, start: float | None,
                     *, single_attempt: bool) -> PiTranscript | None:
    if directory := row.meta.get("pi_log_dir"):
        return next((item for item in transcripts if item.directory == directory), None)
    candidates = list({item.directory: item for item in transcripts}.values())
    near = []
    if start is not None:
        near = [item for item in candidates if start - 1 <= item.started_at <= start + row.secs + 1]
        if near:
            candidates = near
        elif row.meta.get("attempt_start") is not None:
            return None
    matching = [item for item in candidates if item.final_text.strip() == row.answer_text.strip()]
    if len(matching) == 1:
        return matching[0]
    if len(candidates) == 1 and (single_attempt or near):
        return candidates[0]
    return None


@dataclass
class _Log:
    cwd: str = "/work"
    calls: dict[str, tuple[str, dict]] = field(default_factory=dict)
    results: dict[str, PiSourceStep] = field(default_factory=dict)
    assistant: dict[str, None] = field(default_factory=dict)
    final: str = ""

    def tool(self, call_id: str, name: str, payload: dict, fallback: dict, error: bool) -> None:
        tool, args = self.calls.get(call_id, (name, fallback))
        if tool in {"read", "grep"} and isinstance(args, dict) and isinstance(payload, dict):
            output = _text(payload.get("content"))
            addresses = () if error else _tool_addresses(tool, args, output, self.cwd)
            self.results[call_id] = PiSourceStep(tool, addresses, tokens.estimate(output) if tool == "read" else 0)

    def message(self, message: object, *, record_results: bool = True) -> None:
        if not isinstance(message, dict):
            return
        content = message.get("content")
        if message.get("role") == "assistant":
            self.final = _text(content)
            if self.final:
                self.assistant[self.final] = None
            if isinstance(content, list):
                for part in content:
                    if isinstance(part, dict) and part.get("type") == "toolCall" and "id" in part:
                        self.calls[part["id"]] = (part.get("name", ""), part.get("arguments") or {})
        elif message.get("role") == "toolResult" and record_results:
            self.tool(message.get("toolCallId", ""), message.get("toolName", ""), message, {},
                      bool(message.get("isError")))


def _parse(lines: Iterable[bytes]) -> _Log:
    log = _Log()
    for line in lines:
        # Stream past incremental chunks and nested snapshots that duplicate completed messages.
        if (match := _TYPE.match(line)) and match[1] not in _EVENTS:
            continue
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(event, dict):
            continue
        kind = event.get("type")
        if kind == "session":
            log.cwd = event.get("cwd") or log.cwd
        elif kind == "tool_execution_start":
            log.calls[event.get("toolCallId", "")] = (event.get("toolName", ""), event.get("args") or {})
        elif kind == "tool_execution_end":
            log.tool(event.get("toolCallId", ""), event.get("toolName", ""), event.get("result") or {},
                     event.get("args") or {}, bool(event.get("isError")))
        elif kind in {"message", "message_end", "turn_end"}:
            log.message(event.get("message"), record_results=kind != "turn_end")
        elif kind == "agent_end":
            for message in event.get("messages") or []:
                log.message(message, record_results=False)
    return log


def _run_id(lines: Iterable[bytes]) -> str | None:
    # The proxy's /r/<run_id>/w/<window>/v1 route is written to models.json by PiRunner.
    for line in lines:
        if match := _ROUTE.search(line):
            return match[1].decode("ascii")
    return None


def _transcript(directory: str, identity: tuple[str, float], log: _Log) -> PiTranscript:
    run_id, started = identity
    steps = tuple(step for step in log.results.values() if step.addresses)
    return PiTranscript(run_id, PurePosixPath(directory).name, started,
                        frozenset(address for step in steps for address in step.addresses),
                        tuple(log.assistant), log.final, steps)


def archive_transcripts(path: Path) -> Iterator[PiTranscript]:
    """Stream the archive and inspect stream logs, leaving member contents off disk."""
    identities: dict[str, tuple[str, float]] = {}
    logs: dict[str, _Log] = {}
    sessions: dict[str, _Log] = {}
    emitted: set[str] = set()
    with tarfile.open(path, "r|*") as archive:
        for member in archive:
            if not member.isfile():
                continue
            name = PurePosixPath(member.name)
            if name.name == "agent.log":
                directory = str(name.parent)
                with archive.extractfile(member) as stream:
                    logs[directory] = _parse(stream)
            elif name.parts[-3:] == ("home", "pi", "models.json"):
                directory = str(name.parents[2])
                with archive.extractfile(member) as stream:
                    if run_id := _run_id(stream):
                        identities[directory] = (run_id, member.mtime)
            elif name.suffix == ".jsonl" and "sessions" in name.parts:
                index = name.parts.index("sessions")
                if name.parts[index - 2:index] == ("home", "pi"):
                    directory = str(PurePosixPath(*name.parts[:index - 2]))
                    if directory not in emitted and directory not in logs:
                        with archive.extractfile(member) as stream:
                            sessions[directory] = _parse(stream)
                continue
            else:
                continue
            if directory in identities and directory in logs:
                yield _transcript(directory, identities.pop(directory), logs.pop(directory))
                emitted.add(directory)
                sessions.pop(directory, None)
    for directory, identity in identities.items():
        if directory in sessions:
            yield _transcript(directory, identity, sessions[directory])


def directory_transcripts(path: Path) -> Iterator[PiTranscript]:
    for models in sorted(path.glob("pi-*/home/pi/models.json")):
        directory = models.parents[2]
        log = directory / "agent.log"
        if not log.is_file():
            sessions = sorted((models.parent / "sessions").glob("*/*.jsonl"))
            if not sessions:
                continue
            log = sessions[-1]
        with models.open("rb") as stream:
            if run_id := _run_id(stream):
                with log.open("rb") as output:
                    yield _transcript(directory.as_posix(), (run_id, models.stat().st_mtime), _parse(output))
