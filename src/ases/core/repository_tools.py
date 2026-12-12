"""Read-only file tools for user repositories, including non-Python projects."""

from dataclasses import replace
from io import StringIO
from pathlib import Path, PureWindowsPath
from typing import Unpack

from ases import platform, tokens
from ases.core.grep import DEFAULT_TOKENS, GrepOptions, search
from ases.core.handoff import Address as LogAddress
from ases.core.protocol import Action
from ases.core.protocol_run import ToolResult
from ases.java_source import read_java
from ases.repository import repo_files, repo_path

QA_FILE_TOOLS = """\
- list_files {"prefix": "src/", "page": 1} -> file paths under a prefix (both arguments optional)
- read_file {"file": "relative/path", "start_line": 1, "end_line": 80} -> text with line numbers
Use these tools for source, documentation, and configuration outside the Python symbol map.
"""


def _relative_path(root: Path, value: object, *, grep: bool = False) -> object:
    if not isinstance(value, str) or not Path(value).is_absolute():
        return value
    path = Path(value)
    if not path.is_relative_to(root) or ".." in path.parts:
        raise ValueError("Use a path within the task workdir.")
    name = path.relative_to(root).as_posix()
    if grep and "/" not in name:
        name = "./" + name
    return name + "/" if value.endswith("/") else name


def _relative_address(root: Path, value: str) -> str:
    prefix = ""
    if value.startswith(("key:", "api:", "table:", "log:")):
        kind, _, value = value.partition(":")
        prefix = kind + ":"
    windows_path = platform.WINDOWS and PureWindowsPath(value).is_absolute()
    if not value.startswith("/") and not windows_path:
        return prefix + value
    if windows_path:
        value = value.replace("\\", "/")
    checkout = root.as_posix().rstrip("/") + "/"
    if value.startswith(checkout) or windows_path and value.casefold().startswith(checkout.casefold()):
        return prefix + value[len(checkout):]
    path, separator, suffix = value.partition("#")
    if not separator:
        start = 2 if windows_path and value[1:2] == ":" else 0
        head, separator, suffix = value[start:].partition(":")
        path = value[:start] + head
    return prefix + str(_relative_path(root, path)) + separator + suffix


def relative_action_paths(root: Path, action: Action) -> Action:
    args = action.args.copy()
    if action.action in {"read_file", "create_file", "replace"} and "file" in args:
        args["file"] = _relative_path(root, args["file"])
    elif action.action == "list_files" and "prefix" in args:
        prefix = _relative_path(root, args["prefix"])
        args["prefix"] = "" if prefix in (".", "./") else prefix
    elif action.action == "grep":
        for field in ("path", "exclude"):
            if field in args:
                value = args[field]
                args[field] = ([_relative_path(root, item, grep=True) for item in value] if isinstance(value, list)
                               else _relative_path(root, value, grep=True))
    elif action.action == "read" and isinstance(address := args.get("address"), str):
        args["address"] = _relative_address(root, address)
    return replace(action, args=args)


def list_paths(root: Path, prefix: str = "", page: int = 1, *, omit: tuple[Path, ...] = ()) -> str:
    paths = [path.as_posix() for path in repo_files(root, omit=omit) if path.as_posix().startswith(prefix)]
    page = max(1, page)
    start = (page - 1) * 80
    return f"Files matching {prefix!r}: {len(paths)} (page {page})\n" + "\n".join(paths[start:start + 80])


def read_file(root: Path, name: str, start: int, end: int, limit: int, *, omit: tuple[Path, ...] = (),
              track: bool = False) -> str | ToolResult:
    path = repo_path(root, name, omit=omit)
    if path is None or not path.is_file():
        return f"No readable repository file: {name!r}"
    start = max(1, start)
    end = min(max(start, end), start + 239)
    header = f"# {name}\n"
    name = Path(name).as_posix()
    lines = []
    rows, locations = [], []
    offset, rendered = 0, len(header) - 1
    try:
        with (StringIO(read_java(path)) if path.suffix == ".java" else path.open(encoding="utf-8-sig")) as file:
            for number, line in enumerate(file, 1):
                if "\0" in line:
                    return f"File is not text: {name!r}"
                if number >= start:
                    lines.append(f"{number}: {line[:4000].rstrip()}")
                    if track:
                        rendered += 1 + len(lines[-1])
                        # A partial row cannot verify the complete line on the board.
                        if len(line.rstrip()) <= 4000:
                            span = offset, offset + len(line)
                            rows.append((rendered, span))
                            locations.append((LogAddress(name, number, number), span))
                offset += len(line)
                if number >= end:
                    break
    except (OSError, UnicodeError):
        return f"Could not read the text file: {name!r}"
    text = tokens.truncate_to(header + "\n".join(lines), limit)
    if not track:
        return text
    shown = len(text.removesuffix("\n[...truncated]"))
    return ToolResult(text, name, rows=tuple(row for row in rows if row[0] <= shown), locations=tuple(locations))


def grep(root: Path, pattern: str | None = None, *, omit: tuple[Path, ...] = (), skip_logs: bool = False,
         max_tokens: int = DEFAULT_TOKENS, **args: Unpack[GrepOptions]) -> str:
    return search(root, {"pattern": pattern, **args}, all_sources=True,
                  omit=omit, skip_logs=skip_logs, max_tokens=max_tokens).text
