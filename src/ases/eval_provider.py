"""Read OpenCode provider settings for the evaluation agent, before either arm starts."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterator
from pathlib import Path

# Match quoted strings first: URLs, escaped quotes and commas in strings are data.
_STRING = r'"(?:[^"\\]|\\.)*"'
_COMMENTS = re.compile(_STRING + r"|//[^\r\n]*|/\*.*?\*/", re.DOTALL)
_TRAILING = re.compile(_STRING + r"|,(?=\s*[\]}])")


def parse_config(text: str) -> dict:
    """Accept JSON and OpenCode JSONC, without plugins or file interpolation."""
    text = text.removeprefix("\ufeff")
    try:
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            text = _COMMENTS.sub(lambda m: m[0] if m[0][0] == '"' else " ", text)
            text = _TRAILING.sub(lambda m: "" if m[0] == "," else m[0], text)
            data = json.loads(text)
    except (ValueError, RecursionError):
        raise ValueError("Invalid OpenCode JSON or JSONC configuration") from None
    if not isinstance(data, dict):
        raise ValueError("Expected a JSON object for OpenCode config")
    return data


def _default_files() -> Iterator[Path]:
    # Do not discover providers from the untrusted task checkout or its parents.
    try:
        home = Path.home()
    except RuntimeError:
        home = None
    xdg = Path(os.environ.get("XDG_CONFIG_HOME", ""))
    root = xdg if xdg.is_absolute() else home / ".config" if home and home.is_absolute() else None
    if root:
        for name in ("config.json", "opencode.json", "opencode.jsonc"):
            yield root / "opencode" / name
    if home and home.is_absolute():
        for name in ("opencode.json", "opencode.jsonc"):
            yield home / ".opencode" / name
    if directory := os.environ.get("OPENCODE_CONFIG_DIR"):
        for name in ("opencode.json", "opencode.jsonc"):
            yield Path(directory).expanduser().absolute() / name


def _merge(target: dict, source: dict) -> None:
    # A replacement gateway must not inherit credentials for another endpoint.
    if source.get("baseURL") and target.get("baseURL") != source["baseURL"]:
        target.pop("apiKey", None)
    for key, value in source.items():
        if isinstance(value, dict) and isinstance(target.get(key), dict):
            _merge(target[key], value)
        else:
            target[key] = value


def with_defaults(explicit: dict, route: str | None) -> tuple[dict, tuple[Path, ...]]:
    """Fill in a missing provider from user configuration. Explicit values win."""
    if isinstance(route, str) and "/" in route:
        providers = explicit.get("provider")
        selected = providers.get(route.partition("/")[0]) if isinstance(providers, dict) else None
        options = selected.get("options") if isinstance(selected, dict) else None
        if isinstance(options, dict) and options.get("baseURL"):
            return explicit, ()

    config: dict = {}
    sources = []
    for path in dict.fromkeys(_default_files()):
        try:
            if not path.is_file():
                continue
            data = parse_config(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise ValueError("Cannot read default OpenCode configuration as JSON or JSONC") from None
        sources.append(path)
        _merge(config, {key: data[key] for key in ("model", "provider") if key in data})
    _merge(config, explicit)
    return config, tuple(sources)
