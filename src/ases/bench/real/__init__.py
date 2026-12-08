"""Pristine source trees and profiles for real-repository tasks."""

import hashlib
import os
import re
import shutil
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from threading import Lock

TEST_DIR = "test"
_VERIFY_LOCK = Lock()


def _ignore(directory: str, names: list[str]) -> set[str]:
    return {name for name in names if name.casefold() in {"__pycache__", ".env"}
            or name.casefold().startswith(".env.") or (Path(directory) / name).is_junction()}


@dataclass(frozen=True)
class Profile:
    name: str
    version: str
    test_args: tuple[str, ...] = ("test/alltests.py",)


_PROFILES = (Profile("docutils", "0.21.2"), Profile("minipkg", "0.1.0"))


def profile_for(name: str) -> Profile:
    for profile in _PROFILES:
        if profile.name == name:
            return profile
    raise ValueError(f"No suite profile for real repository {name!r}")


def identify(root: Path) -> Profile:
    for profile in _PROFILES:
        if (root / profile.name / "__init__.py").is_file() and (root / profile.test_args[0]).is_file():
            return profile
    raise ValueError(f"No supported real repository source tree at {root}")


def _raise(error: OSError) -> None:
    raise error


def tree_sha256(root: Path, *, allow_directory_links: bool = False) -> str:
    """Hash relative POSIX paths and file contents, excluding Python bytecode directories."""
    root = root.resolve()
    if not root.is_dir():
        raise ValueError(f"Real repository source tree is missing: {root}")
    paths: set[str] = set()
    for directory, dirs, files in root.walk(on_error=_raise):
        ignored = _ignore(str(directory), dirs + files)
        if any(name.casefold() == ".env" or name.casefold().startswith(".env.") for name in ignored):
            raise ValueError("Real repository source tree contains an environment file")
        dirs[:] = [name for name in dirs if name not in ignored]
        paths.update((directory / name).relative_to(root).as_posix()
                     for name in files if name not in ignored)

    digest = hashlib.sha256()
    for relative in sorted(paths):
        path = root / relative
        if path.is_symlink():
            link = path.readlink()
            target = path.resolve()
            if link.anchor or not target.is_relative_to(root):
                raise ValueError(f"Real repository link must point to an included file: {relative}")
            if target.relative_to(root).as_posix() not in paths:
                if allow_directory_links:
                    digest.update(relative.encode("utf-8"))
                    digest.update(b"\0symlink\0")
                    digest.update(os.fsencode(link.as_posix()))
                    continue
                raise ValueError(f"Real repository link must point to an included file: {relative}")
        if not path.is_file():
            raise ValueError(f"Expected a regular file in real repository: {relative}")
        digest.update(relative.encode("utf-8"))
        with path.open("rb") as source:
            while chunk := source.read(128 * 1024):
                digest.update(chunk)
    return digest.hexdigest()


@cache
def _verified_hash(root: Path) -> str:
    return tree_sha256(root)


def verified_source(repo: dict) -> Path:
    name, version = repo["name"], repo["version"]
    if not all(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", part) for part in (name, version)):
        raise ValueError("Invalid real repository name or version")
    root = (Path(os.environ.get("ASES_REAL_SRC", "runs/real-src")) / f"{name}-{version}").resolve()
    with _VERIFY_LOCK:
        actual = _verified_hash(root)
    expected = repo["tree_sha256"]
    if actual != expected:
        raise ValueError(f"Real repository tree SHA-256 mismatch for {root}: expected {expected}, got {actual}")
    return root


def copy_tree(source: Path, dest: Path) -> None:
    shutil.copytree(source, dest, symlinks=True, ignore=_ignore)


def python_files(root: Path, package: str) -> list[Path]:
    """Return the Python sources defining the package and test-suite context."""
    return sorted(path for folder in (package, TEST_DIR) for path in (root / folder).rglob("*.py")
                  if path.is_file() and "__pycache__" not in path.relative_to(root).parts)
