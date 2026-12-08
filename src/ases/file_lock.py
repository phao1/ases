"""Whole-file advisory locks on POSIX and a reserved lock byte on Windows."""

import errno
import time
from typing import IO

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None
    import msvcrt


def lock_file(stream: IO, *, shared: bool = False, blocking: bool = True) -> None:
    if fcntl is not None:
        flags = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
        fcntl.flock(stream, flags if blocking else flags | fcntl.LOCK_NB)
        return

    # Windows locks are mandatory, so leave all data bytes accessible to ordinary readers.
    offset = stream.tell()
    stream.seek(1 << 60)
    try:
        while True:
            try:
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                return
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                    raise
                if not blocking:
                    raise BlockingIOError(errno.EAGAIN, "file is locked") from exc
                time.sleep(.05)
    finally:
        stream.seek(offset)
