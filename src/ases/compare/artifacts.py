"""User test execution and bounded worktree diffs for a comparison."""

import filecmp
import os
import re
import selectors
import stat
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from typing import BinaryIO

from ases import platform
from ases.agents.isolation import Isolation, test_launch
from ases.repository import repo_files

from .source import git_env

DIFF_LIMIT = 200_000
TEST_TIMEOUT = 180


@dataclass(frozen=True)
class Captured:
    exit_code: int | None
    output: str
    timed_out: bool = False
    truncated: bool = False


@contextmanager
def _pipe_reader(pipe: BinaryIO) -> Iterator[Callable[[float], bytes | None]]:
    fd = pipe.fileno()
    if platform.WINDOWS:
        # At most one pending read, so even a noisy process cannot fill an unbounded queue.
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending: Future[bytes] | None = None

            def read(timeout: float) -> bytes | None:
                nonlocal pending
                if pending is None:
                    pending = pool.submit(os.read, fd, 65_536)
                try:
                    chunk = pending.result(timeout=timeout)
                except TimeoutError:
                    return None
                pending = None
                return chunk

            yield read
    else:
        with selectors.DefaultSelector() as selector:
            selector.register(pipe, selectors.EVENT_READ)
            yield lambda timeout: os.read(fd, 65_536) if selector.select(timeout) else None


def _capture(command: str | list[str], cwd: Path, env: dict[str, str], *, timeout: int,
             limit: int, cancelled: Event, tail: bool = False) -> Captured:
    deadline = time.monotonic() + timeout
    output = bytearray()
    timed_out = truncated = False
    with platform.process_tree(command, cwd=cwd, env=env, shell=isinstance(command, str),
                               stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT) as (process, kill):
        assert process.stdout is not None
        eof = False
        with _pipe_reader(process.stdout) as read:
            try:
                while not cancelled.is_set():
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        timed_out = True
                        break
                    poll = min(0.1, remaining)
                    if eof:
                        try:
                            process.wait(timeout=poll)
                            break
                        except subprocess.TimeoutExpired:
                            continue
                    chunk = read(poll)
                    if chunk is None:
                        continue
                    if not chunk:
                        eof = True
                        continue
                    output.extend(chunk)
                    if len(output) > limit:
                        truncated = True
                        if tail:
                            del output[:-limit]
                        else:
                            del output[limit:]
                            break
            finally:
                if process.returncode is None:
                    kill()
                    process.wait()
    exit_code = None if timed_out or cancelled.is_set() else process.returncode
    return Captured(exit_code, output.decode("utf-8", errors="replace"), timed_out, truncated)


def run_test(command: str, workdir: Path, cancelled: Event, *, isolation: Isolation | None = None) -> Captured:
    with TemporaryDirectory(prefix=".test-home-", dir=workdir.parent) as home:
        path = str(Path(sys.executable).parent) + os.pathsep + platform.host_path()
        env = {"HOME": home, "PATH": path, "PYTHONDONTWRITEBYTECODE": "1"}
        try:
            with test_launch(command, workdir, env, isolation) as (argv, child_env):
                result = _capture(argv, workdir, child_env, timeout=TEST_TIMEOUT, limit=8000,
                                  cancelled=cancelled, tail=True)
                if platform.WINDOWS:
                    result = replace(result, output=result.output.replace("\r\n", "\n").replace("\r", "\n"))
                return result
        except OSError as exc:
            return Captured(None, f"Could not start the test command: {exc.strerror}")


def _file_mode(path: Path) -> int:
    try:
        return path.lstat().st_mode
    except FileNotFoundError:
        return 0


def _same_file(a: Path, b: Path, before: int, after: int) -> bool:
    if stat.S_ISLNK(before) and stat.S_ISLNK(after):
        return a.readlink() == b.readlink()
    return (stat.S_ISREG(before) and stat.S_ISREG(after) and (before ^ after) & 0o111 == 0
            and filecmp.cmp(a, b, shallow=False))


@dataclass(frozen=True)
class Changes:
    files_changed: list[str]
    diff_stat: str
    diff: str
    diff_truncated: bool


def _diff_name(path: Path, job_dir: Path) -> str:
    try:
        return Path(os.path.relpath(path, job_dir)).as_posix()
    except ValueError:  # Workspaces may be on a different Windows drive.
        return path.as_posix()


def _diff_paths(original: Path, workdir: Path, relative: Path, job_dir: Path, *,
                existed: bool, exists: bool) -> tuple[str, str]:
    a, b = original / relative, workdir / relative
    # A directory can have been replaced by a link. Never stat through paths absent from that tree's walk.
    old, new = _file_mode(a) if existed else 0, _file_mode(b) if exists else 0
    if _same_file(a, b, old, new):
        return "", ""
    left = _diff_name(a, job_dir) if stat.S_ISREG(old) or stat.S_ISLNK(old) else "/dev/null"
    right = _diff_name(b, job_dir) if stat.S_ISREG(new) or stat.S_ISLNK(new) else "/dev/null"
    return left, right


def changes(original: Path, workdir: Path, job_dir: Path) -> Changes:
    with platform.git_environment(git_env()) as env:
        assert env is not None
        return _changes(original, workdir, job_dir, env)


def _changes(original: Path, workdir: Path, job_dir: Path, env: dict[str, str]) -> Changes:
    old_paths, new_paths = set(repo_files(original)), set(repo_files(workdir))
    prefix_a, prefix_b = f"{_diff_name(original, job_dir)}/", f"{_diff_name(workdir, job_dir)}/"
    prefixes = re.compile(rf'(?<=[ "\t])([ab]/)(?:{re.escape(prefix_a)}|{re.escape(prefix_b)})')
    files, stats, patches = [], [], []
    insertions = deletions = 0
    remaining = DIFF_LIMIT
    truncated = False
    # Complete the diff even after user cancellation so it includes any edits already made.
    cancel = Event()
    for relative in sorted(old_paths | new_paths, key=Path.as_posix):
        left, right = _diff_paths(original, workdir, relative, job_dir,
                                  existed=relative in old_paths, exists=relative in new_paths)
        if not left:
            continue
        files.append(relative.as_posix())
        if left == right:
            stats.append(f" {relative.as_posix()} | special file")
            continue
        command = platform.git_command("-c", "core.quotePath=false", "diff", "--no-index", "--no-color",
                                       "--no-ext-diff", "--no-textconv", "--numstat")
        header_allowance = 8192
        if remaining:
            command.append("--patch")
        result = _capture([*command, "--", left, right], job_dir, env, timeout=30,
                          limit=remaining + header_allowance if remaining else header_allowance, cancelled=cancel)
        truncated |= result.exit_code not in {0, 1} or result.truncated
        summary, _, patch = result.output.partition("\n")
        patch = patch.lstrip("\n")
        nums = summary.split("\t", 2)
        if len(nums) == 3 and all(n.isdecimal() for n in nums[:2]):
            added, removed = map(int, nums[:2])
            insertions += added
            deletions += removed
            bar = "+" * min(added, 32) + "-" * min(removed, 32)
            stats.append(f" {relative.as_posix()} | {added + removed} {bar}".rstrip())
        else:
            stats.append(f" {relative.as_posix()} | {'Bin' if nums[:2] == ['-', '-'] else 'changed'}")

        if patch and remaining:
            patch = "".join(prefixes.sub(r"\1", line)
                            if line.startswith(("diff --git ", "--- ", "+++ ", "Binary files ")) else line
                            for line in patch.splitlines(keepends=True))
            raw = patch.encode()
            patches.append(raw[:remaining].decode("utf-8", errors="ignore"))
            truncated |= len(raw) > remaining
            remaining = max(remaining - len(raw), 0)
        elif not remaining:
            truncated = True
    if files:
        counts = [(len(files), "file", " changed"), (insertions, "insertion", "(+)"), (deletions, "deletion", "(-)")]
        stats.append(" " + ", ".join(f"{count} {label}{'' if count == 1 else 's'}{suffix}"
                                    for count, label, suffix in counts if count))
    return Changes(files, "\n".join(stats), "".join(patches), truncated)
