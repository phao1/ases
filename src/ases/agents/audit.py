"""Find outside paths mentioned in local agent tool arguments."""

import os
import re
from collections.abc import Iterator
from pathlib import Path

from ases import config, platform
from ases.agents.local import json_events

_PATH = re.compile(r"""(?<![\w./:~-])(?:"(/[^"]+)"|'(/[^']+)'|(/(?!/)[^\s"'`|;&<>(){},]+))""")


_WINDOWS_PATH = re.compile(r"""(?i)(?<!\w)(?:"([a-z]:[\\/][^"]+)"|'([a-z]:[\\/][^']+)'|([a-z]:[\\/][^\s"'`|;&<>(){},]+))""")


def _tool_inputs(event: dict) -> Iterator[object]:
    kind = event.get("type")
    if kind in ("tool_execution_start", "tool_call"):
        yield event.get("args", event.get("input"))
    elif kind == "tool_use" and isinstance(part := event.get("part"), dict):
        if isinstance(state := part.get("state"), dict):
            yield state.get("input")
    elif kind in ("message_end", "turn_end", "agent_end"):
        messages = event.get("messages") if kind == "agent_end" else [event.get("message")]
        if not isinstance(messages, list):
            return
        for message in messages:
            if not isinstance(message, dict) or message.get("role") != "assistant":
                continue
            if isinstance(content := message.get("content"), list):
                for block in content:
                    if isinstance(block, dict) and block.get("type") in ("toolCall", "tool_call", "tool_use"):
                        yield block.get("arguments", block.get("input"))


def _paths(value: object) -> Iterator[Path]:
    pending = [("", value)]
    while pending:
        key, item = pending.pop()
        if isinstance(item, dict):
            pending.extend(reversed(tuple(item.items())))
        elif isinstance(item, list):
            pending.extend((key, entry) for entry in reversed(item))
        elif isinstance(item, str) and "\0" not in item:
            path = Path(item)
            if (item.startswith("/") or platform.WINDOWS and path.is_absolute()) and "path" in key.lower():
                yield path
            else:
                for pattern in (_PATH, _WINDOWS_PATH) if platform.WINDOWS else (_PATH,):
                    for match in pattern.finditer(item):
                        yield Path(next(part for part in match.groups() if part is not None))


def outside_access(log: Path, workdir: Path, experiment: Path) -> list[str]:
    targets = (config.REPO_ROOT.resolve(), experiment.resolve())
    workspace = workdir.resolve()
    found: dict[str, None] = {}
    for event in json_events(log):
        for arguments in _tool_inputs(event):
            for path in _paths(arguments):
                normalized = Path(os.path.normpath(path))
                try:
                    resolved = path.resolve()
                except (OSError, RuntimeError, ValueError):
                    resolved = normalized
                if any(not candidate.is_relative_to(workspace) and any(candidate.is_relative_to(root) for root in targets)
                       for candidate in (normalized, resolved)):
                    found[str(normalized)] = None
                    if len(found) == 20:
                        return list(found)
    return list(found)
