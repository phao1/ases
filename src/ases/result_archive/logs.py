"""Repack Pi log archives without copying their filesystem metadata."""

import gzip
import tarfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import BinaryIO
from zlib import error as ZlibError

from .paths import PathTree, safe_parts

_CHUNK = 1024 * 1024
_LOG_SUFFIXES = {".log", ".jsonl", ".txt"}


class _BoundedBytes:
    def __init__(self, file: BinaryIO, limit: int) -> None:
        self.file, self.limit, self.size = file, limit, 0

    def read(self, n: int) -> bytes:
        data = self.file.read(min(n, self.limit - self.size + 1))
        self.size += len(data)
        if self.size > self.limit:
            raise ValueError("Pi log archive exceeds the expansion limit")
        return data


@contextmanager
def _open(source: BinaryIO, limit: int) -> Iterator[tuple[tarfile.TarFile, _BoundedBytes]]:
    try:
        with gzip.GzipFile(fileobj=source) as gzip_file:
            bounded = _BoundedBytes(gzip_file, limit)
            with tarfile.open(fileobj=bounded, mode="r|") as archive:
                yield archive, bounded
            while bounded.read(_CHUNK):
                pass  # Also verify the gzip trailer and enforce the limit on padding.
    except (tarfile.TarError, gzip.BadGzipFile, EOFError, ZlibError) as exc:
        raise ValueError("Invalid Pi log archive") from exc


def _members(archive: tarfile.TarFile, *, strict: bool) -> Iterator[tuple[str, tarfile.TarInfo]]:
    tree = PathTree()
    for member in archive:
        name = member.name if strict else member.name.removeprefix("./")
        try:
            parts = safe_parts(name)
        except ValueError:
            if strict:
                raise
            continue
        if (member.type not in (tarfile.REGTYPE, tarfile.AREGTYPE) or member.sparse is not None
                or Path(name).suffix not in _LOG_SUFFIXES):
            if strict:
                raise ValueError("Unexpected member in Pi log archive")
            continue
        tree.add(parts)
        yield name, member


def verify(source: BinaryIO, limit: int) -> int:
    with _open(source, limit) as (archive, bounded):
        for _ in _members(archive, strict=True):
            pass
        while padding := archive.fileobj.read(_CHUNK):
            if padding.strip(b"\0"):
                raise ValueError("Unexpected trailing data in Pi log archive")
    return bounded.size


def repack(source: BinaryIO, output: BinaryIO, limit: int,
           clean: Callable[[BinaryIO, BinaryIO], None],
           rename: Callable[[list[str]], dict[str, str]]) -> None:
    with TemporaryDirectory(prefix="ases-pi-logs-") as temp:
        files = {}
        with _open(source, limit) as (archive, _):
            for name, member in _members(archive, strict=False):
                staged = Path(temp) / str(len(files))
                with archive.extractfile(member) as log, staged.open("wb") as target:
                    clean(log, target)
                files[name] = staged
        names = rename(list(files))
        with gzip.GzipFile(filename="", fileobj=output, mode="wb", mtime=0, compresslevel=1) as gz:
            with tarfile.open(fileobj=gz, mode="w|") as archive:
                for original, name in sorted(names.items(), key=lambda pair: pair[1]):
                    path = files[original]
                    with path.open("rb") as log:
                        info = tarfile.TarInfo(name)
                        info.mode = 0o600
                        info.size = path.stat().st_size
                        archive.addfile(info, log)
