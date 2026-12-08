"""Shared process and log handling for local coding agents."""

import json
import os
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from threading import Event

from ases.agents.isolation import Isolation, Mount
from ases.gateway.client import ReplyTruncated
from ases.privacy import SecretRedactor

_KILLED = -getattr(signal, "SIGKILL", 9)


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


def stage_node(node: Path, directory: Path) -> None:
    if sys.platform == "win32":
        shutil.copy2(node, directory / "node.exe")
    else:
        (directory / "node").symlink_to(node)


def node_package_command(executable: Path, node: Path, package: str) -> list[str]:
    if sys.platform != "win32" or executable.suffix.lower() not in {".cmd", ".bat", ".ps1"}:
        return [str(executable)]
    modules = executable.parent.parent if executable.parent.name == ".bin" else executable.parent / "node_modules"
    root = (modules / package).resolve()
    try:
        binary = json.loads((root / "package.json").read_text(encoding="utf-8"))["bin"]
        entry = binary[executable.stem] if isinstance(binary, dict) else binary
        target = (root / entry).resolve()
    except (OSError, ValueError, KeyError, TypeError):
        raise OSError(f"Cannot resolve the npm entry point for {package}") from None
    if not target.is_relative_to(root) or not target.is_file():
        raise OSError(f"Cannot resolve the npm entry point for {package}")
    return [str(node), str(target)]


def kill_group(process: subprocess.Popen) -> None:
    if sys.platform == "win32":
        if process.poll() is None:
            try:
                tool = Path(os.environ.get("SYSTEMROOT", r"C:\Windows")) / "System32" / "taskkill.exe"
                result = subprocess.run([str(tool), "/PID", str(process.pid), "/T", "/F"],
                                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3)
                if result.returncode and process.poll() is None:
                    process.kill()
            except (OSError, subprocess.TimeoutExpired):
                if process.poll() is None:
                    process.kill()
        return
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def process_group_options() -> dict:
    if sys.platform == "win32":
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


def run_local(command: list[str], workdir: Path, home: Path, env: dict[str, str], *,
              prompt: bytes, timeout_s: float, cancelled: Event | None, redact: SecretRedactor,
              isolation: Isolation, mounts: tuple[Mount, ...], private: tuple[Path, ...],
              final_text: Callable[[Path], str]) -> AgentResult:
    log_path = home.parent / "agent.log"
    log_path.touch()
    if cancelled is not None and cancelled.is_set():
        return AgentResult("", _KILLED, 0, log_path, False)
    start = time.monotonic()
    timed_out = False
    argv = isolation.command(command, workdir, home, mounts=mounts, private=private)
    with subprocess.Popen(argv, cwd=workdir, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, **process_group_options()) as process:
        deadline = start + timeout_s
        pending = redact.bytes(prompt)
        try:
            while True:
                remaining = deadline - time.monotonic()
                stopped = cancelled is not None and cancelled.is_set()
                if remaining <= 0 or stopped:
                    timed_out = not stopped
                    kill_group(process)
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
            kill_group(process)
    log_path.write_bytes(redact.bytes(stdout))
    if stderr:
        log_path.with_name("agent.stderr.log").write_bytes(redact.bytes(stderr))
    try:
        answer = final_text(log_path)
    except ReplyTruncated:
        raise AgentReplyTruncated(log_path) from None
    return AgentResult(answer, process.returncode, time.monotonic() - start, log_path, timed_out)
