"""Apply exact, single-occurrence text replacements in a checkout."""

from collections.abc import Iterable
from pathlib import Path
from typing import TypedDict

from ases.repository import repo_path


class Patch(TypedDict):
    file: str
    old: str
    new: str


def patched_files(repo: Path, patches: Iterable[Patch], *, label: str) -> dict[Path, str]:
    updated: dict[Path, str] = {}
    for patch in patches:
        path = repo_path(repo, patch["file"])
        if path is None:
            raise ValueError(f"Patch path must be relative to the repo: {patch['file']}")
        file = path.relative_to(repo.resolve())
        source = updated[file] if file in updated else (repo / file).read_text(encoding="utf-8")
        if not patch["old"] or source.count(patch["old"]) != 1:
            raise ValueError(f"Expected one patch match in {file.as_posix()} for {label}")
        updated[file] = source.replace(patch["old"], patch["new"], 1)
    return updated


def apply_patches(repo: Path, patches: Iterable[Patch], *, label: str) -> None:
    for file, source in patched_files(repo, patches, label=label).items():
        (repo / file).write_text(source, encoding="utf-8", newline="\n")
