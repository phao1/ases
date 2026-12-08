"""Shared process and log handling for local coding agents."""

import json
import subprocess
import time
from collections.abc import Callable, Iterator
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
from threading import Event

from ases import platform
from ases.agents.isolation import Isolation, Mount
from ases.gateway.client import ReplyTruncated
from ases.privacy import SecretRedactor


@dataclass
class AgentResult:
    final_text: str
    exit_code: int
    secs: float
    log_path: Path
    timed_out: bool


class AgentReplyTruncated(ReplyTruncated):
    def __init__(self, log_path: Path) -> None:
        super().__init__()
        self.log_path = log_path


def json_events(path: Path) -> Iterator[dict]:
    with path.open(encoding="utf-8", errors="replace") as stream:
        for line in stream:
            try:
                event = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if isinstance(event, dict):
                yield event


def executable_in_sandbox(executable: Path) -> tuple[Path, Mount]:
    real = executable.resolve()
    for directory in reversed(real.parents):
        if directory.name == "node_modules":
            target = Path("/opt/ases-kernel/node_modules")
            return target / real.relative_to(directory), Mount(directory, target)
    target = Path("/opt/ases-kernel/bin") / real.name
    return target, Mount(real, target)


def run_local(command: list[str], workdir: Path, home: Path, env: dict[str, str], *,
              prompt: bytes, timeout_s: float, cancelled: Event | None, redact: SecretRedactor,
              isolation: Isolation, mounts: tuple[Mount, ...], private: tuple[Path, ...],
              final_text: Callable[[Path], str]) -> AgentResult:
    log_path = home.parent / "agent.log"
    log_path.touch()
    if cancelled is not None and cancelled.is_set():
        return AgentResult("", platform.KILLED_EXIT_CODE, 0, log_path, False)
    start = time.monotonic()
    timed_out = False
    argv = isolation.command(command, workdir, home, mounts=mounts, private=private)
    pending = redact.bytes(prompt)
    stdin = platform.input_file(pending) if platform.WINDOWS else nullcontext(subprocess.PIPE)
    with stdin as source, platform.process_tree(argv, cwd=workdir, env=env, stdin=source, stdout=subprocess.PIPE,
                                               stderr=subprocess.PIPE) as (process, kill):
        deadline = start + timeout_s
        if platform.WINDOWS:
            pending = None
        try:
            while True:
                remaining = deadline - time.monotonic()
                stopped = cancelled is not None and cancelled.is_set()
                if remaining <= 0 or stopped:
                    timed_out = not stopped
                    kill()
                    try:
                        stdout, stderr = process.communicate(timeout=1)
                    except subprocess.TimeoutExpired as exc:
                        stdout, stderr = exc.stdout or b"", exc.stderr or b""
                    break
                timeout = min(0.2, remaining) if cancelled is not None else remaining
                try:
                    stdout, stderr = process.communicate(pending, timeout=timeout)
                    break
                except subprocess.TimeoutExpired:
                    pending = None
        finally:
            kill()
    log_path.write_bytes(redact.bytes(stdout))
    if stderr:
        log_path.with_name("agent.stderr.log").write_bytes(redact.bytes(stderr))
    try:
        answer = final_text(log_path)
    except ReplyTruncated:
        raise AgentReplyTruncated(log_path) from None
    return AgentResult(answer, process.returncode, time.monotonic() - start, log_path, timed_out)
