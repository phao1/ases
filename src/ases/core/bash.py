"""Run a shell command and identify worktree changes without reading file contents."""

import math
import os
import selectors
import shutil
import stat
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from itertools import islice
from pathlib import Path

from ases import platform, tokens
from ases.repository import repo_files

_PRIVATE_ENV = ("OPENAI_", "ANTHROPIC_", "OPENCODE_CONFIG", "ASES_", "_PYI", "_MEI", "STATICX_")
_CACHE_DIRS = (".ases", ".mypy_cache", ".ruff_cache", ".tox", ".nox")
DEFAULT_TIMEOUT = 120
MAX_TIMEOUT = 600


@dataclass(frozen=True)
class BashResult:
    text: str
    changed: frozenset[str] = frozenset()
    # Only a completed process has a status. Never infer it from command output.
    returncode: int | None = None
    # Only the executor's own deadline can set this, never a child exit or signal.
    timed_out: bool = False


def _environment(private_values: tuple[str, ...]) -> dict[str, str]:
    env = {}
    for name, value in os.environ.items():
        folded = name.upper()
        keep = folded.endswith("_PROXY") or folded in {"SSL_CERT_FILE", "SSL_CERT_DIR", "NODE_EXTRA_CA_CERTS"}
        if not folded.startswith(_PRIVATE_ENV) and (keep or value not in private_values):
            env[name] = value
    if getattr(sys, "frozen", False) or "LD_LIBRARY_PATH_ORIG" in env:
        platform.restore_library_path(env)
    return env


def _snapshot(root: Path, omit: tuple[Path, ...]) -> dict[str, tuple[int, ...]]:
    stamps = {}
    for path in repo_files(root, omit=(*omit, *(root / name for name in _CACHE_DIRS))):
        if path.name == ".coverage" or path.name.startswith(".coverage."):
            continue
        try:
            info = (root / path).lstat()
        except OSError:
            continue
        if stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode):
            stamps[path.as_posix()] = (info.st_dev, info.st_ino, info.st_mode, info.st_size,
                                       info.st_mtime_ns, info.st_ctime_ns)
    return stamps


@dataclass
class _Output:
    capacity: int
    head: bytearray = field(default_factory=bytearray)
    tail: bytearray = field(default_factory=bytearray)
    size: int = 0

    def append(self, chunk: bytes) -> None:
        self.size += len(chunk)
        room = self.capacity - len(self.head)
        self.head.extend(chunk[:room])
        self.tail.extend(chunk[room:])
        del self.tail[:max(0, len(self.tail) - self.capacity)]

    def render(self, budget: int, redact: Callable[[str], str]) -> str:
        if self.size == len(self.head) + len(self.tail):
            text = redact((self.head + self.tail).decode("utf-8", errors="replace"))
            if tokens.estimate(text) <= budget:
                return text
            head = tail = text
        else:
            head, tail = (redact(part.decode("utf-8", errors="replace")) for part in (self.head, self.tail))
        marker = "\n[...command output truncated...]\n"
        room = max(0, budget - tokens.estimate(marker))
        return (tokens.truncate_to(head, room // 2, marker="") + marker
                + tokens.truncate_to(tail[::-1], room - room // 2, marker="")[::-1])


def _execute(shell: str, command: str, root: Path, timeout: float, env: dict[str, str],
             output: _Output) -> tuple[str, int | None, bool]:
    argv = [shell, "-c", command]
    with platform.process_tree(argv, cwd=root, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT, bufsize=0) as (process, kill):
        deadline = time.monotonic() + timeout
        try:
            assert process.stdout is not None
            with selectors.DefaultSelector() as selector:
                selector.register(process.stdout, selectors.EVENT_READ)
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or not selector.select(remaining):
                        raise subprocess.TimeoutExpired(argv, timeout)
                    chunk = os.read(process.stdout.fileno(), 65536)
                    if not chunk:
                        break
                    output.append(chunk)
            process.wait(timeout=max(0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            kill()
            return f"Bash timed out after {timeout:g} seconds (exit code {process.wait()}).", None, True
        except BaseException:
            kill()
            raise
    return f"Bash exit code {process.returncode}.", process.returncode, False


def run_bash(root: Path, args: dict, budget: int, omit: tuple[Path, ...], *,
             private_values: tuple[str, ...] = (), redact: Callable[[str], str] = str) -> BashResult:
    command, timeout = args.get("command"), args.get("timeout", DEFAULT_TIMEOUT)
    if not isinstance(command, str) or not command.strip() or "\0" in command:
        return BashResult("Bash requires a nonempty command string.")
    if type(timeout) not in (int, float) or timeout <= 0 or isinstance(timeout, float) and not math.isfinite(timeout):
        return BashResult("Bash timeout must be a positive number of seconds.")
    if platform.WINDOWS:
        return BashResult("Bash execution requires a POSIX environment.")
    timeout = min(timeout, MAX_TIMEOUT)
    changed: frozenset[str] = frozenset()
    output = _Output(max(256, budget * 2))
    try:
        shell = shutil.which("bash") or shutil.which("sh")
        if shell is None:
            return BashResult("Bash could not find bash or sh.")
        env = _environment(private_values)
        before = _snapshot(root, omit)
        try:
            status, code, timed_out = _execute(shell, command, root, timeout, env, output)
        finally:
            after = _snapshot(root, omit)
            changed = frozenset(path for path in before.keys() | after.keys() if before.get(path) != after.get(path))
    except Exception as exc:
        status = redact(f"Bash failed: {exc}")
        code, timed_out = None, False
    if changed:
        names = ", ".join(islice(sorted(changed), 10))
        status += "\n" + tokens.truncate_to(redact(f"Changed paths ({len(changed)}): {names}"), budget // 4)
    return BashResult(status + "\n" + output.render(budget - tokens.estimate(status + "\n"), redact),
                      changed, code, timed_out=timed_out)
