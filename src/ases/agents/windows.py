"""Locate the native Windows executables behind the npm packages."""

import json
import os
import shutil
from pathlib import Path

from ases import config

_PI_PACKAGE = Path("@earendil-works/pi-coding-agent")
_JS_SUFFIXES = {".js", ".mjs", ".cjs"}


def native_executable(*candidates: str | Path | None) -> Path | None:
    for candidate in candidates:
        if candidate and (found := shutil.which(str(Path(candidate).expanduser()))):
            path = Path(found)
            if path.suffix.casefold() == ".exe":
                return path.absolute()
    return None


def pi_entry(override: str | None = None) -> Path | None:
    local = config.REPO_ROOT / ".tools" / "node_modules" / _PI_PACKAGE
    for candidate in (override, str(local), "pi.cmd"):
        if not candidate:
            continue
        path = Path(candidate).expanduser()
        if not path.exists() and (found := shutil.which(str(path))):
            path = Path(found)
        if path.suffix.casefold() in _JS_SUFFIXES and path.is_file():
            return path.resolve()
        if path.suffix.casefold() in {".cmd", ".ps1"} and path.is_file():
            prefix = path.parent
            modules = prefix.parent if prefix.name.casefold() == ".bin" else prefix / "node_modules"
            path = modules / _PI_PACKAGE
        try:
            root = path.resolve()
            metadata = json.loads((root / "package.json").read_text(encoding="utf-8"))
            binary = metadata["bin"]
            entry = (root / (binary["pi"] if isinstance(binary, dict) else binary)).resolve()
            if entry.is_relative_to(root) and entry.suffix.casefold() in _JS_SUFFIXES and entry.is_file():
                return entry
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return None


def git_bash() -> Path | None:
    """Look next to Git and in the standard per-user and system installation directories."""
    override = os.environ.get("ASES_GIT_BASH")
    if override and (path := native_executable(override)) is not None and path.name.casefold() == "bash.exe":
        return path
    roots = []
    if git := native_executable("git.exe"):
        roots.extend(git.parents[:3])
    for name in ("ProgramW6432", "ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        if parent := os.environ.get(name):
            folder = Path(parent) / "Programs" if name == "LOCALAPPDATA" else Path(parent)
            roots.append(folder / "Git")
    for root in roots:
        for directory in (root / "bin", root / "usr" / "bin"):
            bash = directory / "bash.exe"
            if bash.is_file():
                return bash.absolute()
    return None
