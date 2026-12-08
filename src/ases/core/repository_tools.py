"""Read-only file tools for user repositories, including non-Python projects."""

import re
from io import StringIO
from pathlib import Path

from ases import tokens
from ases.java_source import read_java
from ases.knowledge.logs import is_log
from ases.repository import excluded, repo_files, source_documents

QA_FILE_TOOLS = """\
- list_files {"prefix": "src/", "page": 1} -> file paths under a prefix (both arguments optional)
- read_file {"file": "relative/path", "start_line": 1, "end_line": 80} -> text with line numbers
Use these tools for source, documentation, and configuration outside the Python symbol map.
"""


def repo_path(root: Path, name: str) -> Path | None:
    relative = Path(name)
    if not relative.parts or relative.is_absolute() or any(part == ".." or excluded(part) for part in relative.parts):
        return None
    path = (root / relative).resolve()
    if path.is_relative_to(root) and not any(excluded(part) for part in path.relative_to(root).parts):
        return path
    return None


def list_paths(root: Path, prefix: str = "", page: int = 1) -> str:
    paths = [path.as_posix() for path in repo_files(root) if path.as_posix().startswith(prefix)]
    page = max(1, page)
    start = (page - 1) * 80
    return f"Files matching {prefix!r}: {len(paths)} (page {page})\n" + "\n".join(paths[start:start + 80])


def read_file(root: Path, name: str, start: int, end: int, limit: int) -> str:
    path = repo_path(root, name)
    if path is None or not path.is_file():
        return f"No readable repository file: {name!r}"
    start = max(1, start)
    end = min(max(start, end), start + 239)
    lines = []
    try:
        with (StringIO(read_java(path)) if path.suffix == ".java" else path.open(encoding="utf-8-sig")) as file:
            for number, line in enumerate(file, 1):
                if "\0" in line:
                    return f"File is not text: {name!r}"
                if number >= start:
                    lines.append(f"{number}: {line[:4000].rstrip()}")
                if number >= end:
                    break
    except (OSError, UnicodeError):
        return f"Could not read the text file: {name!r}"
    return tokens.truncate_to(f"# {name}\n" + "\n".join(lines), limit)


def grep(root: Path, pattern: str, *, omit: tuple[Path, ...] = (), skip_logs: bool = False) -> str:
    try:
        regex = re.compile(pattern)
    except re.error as exc:
        return f"Invalid regular expression: {exc}"
    hits = []
    if skip_logs:
        omit = (*omit, *(root / path for path in repo_files(root, omit=omit) if is_log(path)))
    for path, text in source_documents(root, for_grep=True, omit=omit):
        if text is None:
            continue
        lines = StringIO(text) if path.suffix == ".java" else text.splitlines()
        for number, line in enumerate(lines, 1):
            if regex.search(line.removesuffix("\n")[:4000]):
                hits.append(f"{path}:{number}: {line.strip()[:160]}")
                if len(hits) == 25:
                    return "\n".join([*hits, "(first 25 matches)"])
    return "\n".join(hits) or "No matches."
