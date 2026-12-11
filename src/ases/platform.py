"""OS primitives used by source runs and their artifacts."""

from __future__ import annotations

import errno
import os
import shutil
import signal
import stat
import subprocess
import sys
import time
from collections.abc import Callable, Iterator, MutableMapping
from contextlib import ExitStack, contextmanager, nullcontext
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory, TemporaryFile
from threading import Event
from typing import IO, Any, BinaryIO

WINDOWS = sys.platform == "win32"
KILLED_EXIT_CODE = 1 if WINDOWS else -signal.SIGKILL


class ProcessCancelled(RuntimeError):
    pass


def lock_file(file: IO[Any], *, blocking: bool = True, shared: bool = False) -> None:
    """Hold a lock until the stream closes. On Windows use a dedicated lock file."""
    if not WINDOWS:
        import fcntl

        mode = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
        fcntl.flock(file, mode if blocking else mode | fcntl.LOCK_NB)
        return

    import msvcrt

    descriptor = file.fileno()
    position = os.lseek(descriptor, 0, os.SEEK_CUR)
    os.lseek(descriptor, 0, os.SEEK_SET)
    try:
        while True:
            try:
                msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
                return
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                    raise
                if not blocking:
                    raise BlockingIOError(errno.EAGAIN, "File is locked") from exc
                time.sleep(0.05)
    finally:
        os.lseek(descriptor, position, os.SEEK_SET)


@contextmanager
def open_locked(path: Path, mode: str, *, encoding: str | None = None, newline: str | None = None,
                shared: bool = False) -> Iterator[IO[Any]]:
    """Open data under a lock held until buffered writes are flushed."""
    with ExitStack() as stack:
        if WINDOWS:
            target = path.resolve()
            guard = stack.enter_context(target.with_name(target.name + ".lock").open("a+b"))
            lock_file(guard, shared=shared)
        stream = stack.enter_context(path.open(mode, encoding=encoding, newline=newline))
        if not WINDOWS:
            lock_file(stream, shared=shared)
        yield stream


def process_group_flags() -> dict[str, bool | int]:
    if WINDOWS:
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


def restore_library_path(env: MutableMapping[str, str]) -> None:
    """Undo the PyInstaller bootloader's library search path for system executables."""
    if "LD_LIBRARY_PATH_ORIG" in env:
        env["LD_LIBRARY_PATH"] = env["LD_LIBRARY_PATH_ORIG"]
    else:
        env.pop("LD_LIBRARY_PATH", None)


def _kill_group(process: subprocess.Popen) -> None:
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


@contextmanager
def process_tree(command: str | list[str], **options: Any) -> Iterator[tuple[subprocess.Popen, Callable[[], None]]]:
    """Start a process in a group and provide a callback to terminate the entire tree."""
    if not WINDOWS:
        with subprocess.Popen(command, **options, **process_group_flags()) as process:
            yield process, lambda: _kill_group(process)
        return

    from ases._win32 import CREATE_SUSPENDED, Job

    with Job() as job:
        flags = process_group_flags()
        flags["creationflags"] |= CREATE_SUSPENDED
        with subprocess.Popen(command, **options, **flags) as process:
            try:
                job.start(process.pid)
            except BaseException:
                process.kill()
                raise
            try:
                yield process, job.kill
            finally:
                job.close()


def run_process(command: list[str], *, timeout: float | None = None, input: str | bytes | None = None,
                cancelled: Event | None = None, **options: Any) -> subprocess.CompletedProcess:
    """Like subprocess.run, with tree-wide timeout cleanup on Windows."""
    if not WINDOWS:
        return subprocess.run(command, timeout=timeout, input=input, **options)
    if cancelled is not None and cancelled.is_set():
        raise ProcessCancelled("Process cancelled")
    if options.pop("capture_output", False):
        options.update(stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    check = options.pop("check", False)
    if isinstance(input, str):
        input = input.encode(options.get("encoding", "utf-8"))
    with input_file(input) if input is not None else nullcontext() as stdin:
        if stdin is not None:
            options["stdin"] = stdin
        with process_tree(command, **options) as (process, kill):
            deadline = time.monotonic() + timeout if timeout is not None else None
            while True:
                if cancelled is not None and cancelled.is_set():
                    kill()
                    process.communicate()
                    raise ProcessCancelled("Process cancelled")
                remaining = max(0.0, deadline - time.monotonic()) if deadline is not None else None
                wait = remaining if cancelled is None else 0.1 if remaining is None else min(0.1, remaining)
                try:
                    stdout, stderr = process.communicate(timeout=wait)
                    break
                except subprocess.TimeoutExpired:
                    if cancelled is not None and (deadline is None or time.monotonic() < deadline):
                        continue
                    kill()
                    stdout, stderr = process.communicate()
                    # TimeoutExpired carries bytes even when the caller requests text mode.
                    encoding = process.encoding or "utf-8"
                    output = stdout.encode(encoding) if isinstance(stdout, str) else stdout
                    errors = stderr.encode(encoding) if isinstance(stderr, str) else stderr
                    raise subprocess.TimeoutExpired(command, timeout, output=output, stderr=errors) from None
            result = subprocess.CompletedProcess(command, process.returncode, stdout, stderr)
            if check:
                result.check_returncode()
            return result


@contextmanager
def input_file(data: bytes) -> Iterator[BinaryIO]:
    """Supply stdin without a pipe write that can block past a Windows deadline."""
    with TemporaryFile() as stream:
        stream.write(data)
        stream.seek(0)
        yield stream


def windows_environment(home: Path) -> dict[str, str]:
    """Allowlist the Win32 runtime variables and put user data in a private home."""
    if not WINDOWS:
        return {}
    temp = home / "tmp"
    temp.mkdir(exist_ok=True)
    root = _system_root()
    return {"SYSTEMROOT": root, "COMSPEC": os.environ.get("COMSPEC") or str(Path(root) / "System32" / "cmd.exe"),
            "PATHEXT": os.environ.get("PATHEXT") or ".COM;.EXE;.BAT;.CMD", "TEMP": str(temp), "TMP": str(temp),
            "HOME": str(home), "USERPROFILE": str(home), "APPDATA": str(home), "LOCALAPPDATA": str(home),
            "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}


def _system_root() -> str:
    return os.environ.get("SYSTEMROOT") or os.environ.get("WINDIR") or r"C:\Windows"


def host_path() -> str:
    default = str(Path(_system_root()) / "System32") if WINDOWS else os.defpath
    return os.environ.get("PATH", default)


def git_command(*args: str) -> list[str]:
    if WINDOWS:
        git = shutil.which("git.exe")
        return [git if git and Path(git).suffix.casefold() == ".exe" else "git.exe", "-c", "core.longpaths=true", *args]
    return ["git", *args]


@contextmanager
def git_environment(env: dict[str, str] | None = None) -> Iterator[dict[str, str] | None]:
    if WINDOWS:
        with TemporaryDirectory(prefix="ag-") as home:
            yield {"PATH": host_path(), "GIT_TERMINAL_PROMPT": "0", **(env or {}),
                   **windows_environment(Path(home))}
    else:
        yield env


def run_git(*args: str, env: dict[str, str] | None = None, **options: Any) -> subprocess.CompletedProcess:
    with git_environment(env) as child_env:
        return run_process(git_command(*args), env=child_env, **options)


def atomic_replace(source: os.PathLike[str] | str, dest: os.PathLike[str] | str) -> None:
    for attempt in range(7):
        try:
            os.replace(source, dest)
            return
        except OSError as exc:
            if not WINDOWS or getattr(exc, "winerror", None) not in (5, 32, 33) or attempt == 6:
                raise
            time.sleep(0.025 * (attempt + 1))


def atomic_write_text(path: Path, text: str, *, mode: int | None = None) -> None:
    staged = None
    try:
        prefix = f".{path.name}." if mode is not None else None
        with NamedTemporaryFile("w", encoding="utf-8", newline="\n", dir=path.parent, prefix=prefix,
                                delete=False) as stream:
            staged = Path(stream.name)
            if mode is not None and not WINDOWS:
                os.fchmod(stream.fileno(), mode)
            stream.write(text)
        atomic_replace(staged, path)
    finally:
        if staged is not None:
            staged.unlink(missing_ok=True)


def rmtree(path: Path, *, ignore_errors: bool = False) -> None:
    if not WINDOWS:
        shutil.rmtree(path, ignore_errors=ignore_errors)
        return

    def clear_readonly(func: Callable[[str], None], name: str, error: BaseException) -> None:
        if isinstance(error, PermissionError):
            try:
                os.chmod(name, stat.S_IWRITE)
                func(name)
            except OSError:
                if not ignore_errors:
                    raise
        elif not ignore_errors:
            raise error

    shutil.rmtree(path, onexc=clear_readonly)


def open_regular(path: Path) -> BinaryIO:
    if WINDOWS:
        from ases._win32 import open_nofollow

        stream = open_nofollow(path)
    else:
        stream = os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb")
    if stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
        return stream
    stream.close()
    raise ValueError("Expected a regular file")


def windows_memory() -> tuple[int, int]:
    from ases._win32 import physical_memory

    return physical_memory()
