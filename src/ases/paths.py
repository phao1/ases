"""Validate repository names before passing them to filesystem APIs."""

import re
from pathlib import Path, PureWindowsPath

from ases import platform

_WINDOWS_UNSAFE = re.compile(r'[\\/:<>"|?*\x00-\x1f\x7f]')


def windows_filename(part: str) -> bool:
    return (bool(part) and not part.endswith((" ", ".")) and not _WINDOWS_UNSAFE.search(part)
            and not PureWindowsPath(part).is_reserved())


def repo_relative(name: str) -> Path | None:
    if "\\" in name or "\0" in name or PureWindowsPath(name).drive:
        return None
    path = Path(name)
    if not path.parts or path.anchor or ".." in path.parts:
        return None
    if platform.WINDOWS and not all(windows_filename(part) for part in path.parts):
        return None
    return path
