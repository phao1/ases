"""Messages exchanged by the orchestrator and its tools."""

import json
from dataclasses import dataclass, field


@dataclass
class Evidence:
    file: str
    line: int
    text: str = ""

    def render(self) -> str:
        return f"{self.file}:{self.line} {self.text}".rstrip()


@dataclass
class Note:
    kind: str
    content: str
    evidence: list[Evidence] = field(default_factory=list)

    def render(self) -> str:
        return "\n".join([f"[{self.kind}] {self.content}", *(e.render() for e in self.evidence)])


@dataclass
class Action:
    action: str
    args: dict
    scratchpad: str = ""


def parse_action(text: str) -> Action:
    decoder = json.JSONDecoder()
    pos = text.find("{")
    while pos != -1:
        try:
            obj, end = decoder.raw_decode(text, pos)
        except ValueError:
            pos = text.find("{", pos + 1)
            continue
        name = obj.get("action")
        if isinstance(name, str) and name.strip():
            args = {k: v for k, v in obj.items() if k not in ("action", "scratchpad", "args")}
            nested = obj.get("args")
            if isinstance(nested, dict):
                args.update(nested)
            pad = obj.get("scratchpad")
            return Action(name, args, pad if isinstance(pad, str) else "")
        pos = text.find("{", end)
    return Action("invalid", {"error": "Expected a JSON object with an action name"})
