"""File locking with separate lock files for Windows data streams."""

import errno
import os
import time
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import IO

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None
    import msvcrt


def lock_file(stream: IO, *, shared: bool = False, blocking: bool = True) -> None:
    """Hold a lock until the stream closes. On Windows, pass a dedicated lock file."""
    if fcntl is not None:
        flags = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
        fcntl.flock(stream, flags if blocking else flags | fcntl.LOCK_NB)
        return

    descriptor = stream.fileno()
    offset = os.lseek(descriptor, 0, os.SEEK_CUR)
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
                    raise BlockingIOError(errno.EAGAIN, "file is locked") from exc
                time.sleep(.05)
    finally:
        os.lseek(descriptor, offset, os.SEEK_SET)


@contextmanager
def open_locked(path: Path, mode: str, *, encoding: str | None = None, shared: bool = False) -> Iterator[IO]:
    """Open a data stream and keep its lock held until buffered writes are flushed."""
    with ExitStack() as stack:
        if fcntl is None:
            # Windows byte-range locks are mandatory. Keep them away from JSONL data readers.
            target = path.resolve()
            guard = stack.enter_context(target.with_name(target.name + ".lock").open("a+b"))
            lock_file(guard, shared=shared)
        stream = stack.enter_context(path.open(mode, encoding=encoding))
        if fcntl is not None:
            lock_file(stream, shared=shared)
        yield stream
