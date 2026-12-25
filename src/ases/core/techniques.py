"""Select and resolve the techniques used by the core solver."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, replace
from typing import Literal

from ases.config import SWEEP_MIN_REGIONS
from ases.core.messages import PROTOCOLS, ProtocolVersion
from ases.knowledge.address import PROFILES, IndexProfile

Toggle = Literal["auto", "on", "off"]
SplitMode = Literal["auto", "static", "question"]
RoundLimit = Literal["auto", "1", "2", "3"]
SPLIT_MODES = ("auto", "static", "question")
_OPTIONS = {"index": ("auto", *PROFILES), "protocol": ("auto", *PROTOCOLS),
            "split": SPLIT_MODES,
            **dict.fromkeys(("consult", "sweep", "verify", "global_view", "recursive", "resolve"),
                            ("auto", "on", "off"))}

# An exploratory CLI control, outside the frozen formal protocol and Portal menu.
_CLI_OPTIONS = {**_OPTIONS, "consult_rounds": ("auto", "1", "2", "3")}


@dataclass(frozen=True)
class Techniques:
    index: Literal["auto", "code", "knowledge"] = "auto"
    protocol: Literal["auto", "v1", "v2"] = "auto"
    consult: Toggle = "auto"
    sweep: Toggle = "auto"
    verify: Toggle = "auto"
    global_view: Toggle = "auto"
    recursive: Toggle = "auto"
    resolve: Toggle = "auto"
    split: SplitMode = "auto"
    consult_rounds: RoundLimit = "auto"

    def __post_init__(self) -> None:
        for name, options in _CLI_OPTIONS.items():
            if getattr(self, name) not in options:
                raise ValueError(f"{name} must be one of {', '.join(options)}")
        if self.consult_rounds != "auto" and (self.protocol == "v1" or self.consult == "off"):
            raise ValueError("consult_rounds requires protocol=v2 and consult=on")
        if self.consult == "on" and self.protocol == "v1":
            raise ValueError("consult=on requires protocol=v2")
        if self.global_view == "on" and self.index == "code":
            raise ValueError("global_view=on requires index=knowledge")

    @classmethod
    def options(cls) -> dict[str, tuple[str, ...]]:
        return _OPTIONS.copy()

    @classmethod
    def parse(cls, value: object) -> Techniques:
        if isinstance(value, cls):
            return value
        if not isinstance(value, Mapping):
            raise ValueError("techniques must be an object")
        for name in value:
            if name not in _CLI_OPTIONS:
                raise ValueError(f"Unknown technique {name!r}")
        return cls(**value)

    @classmethod
    def from_flags(cls, flags: Iterable[str]) -> Techniques:
        values: dict[str, str] = {}
        for flag in flags:
            for assignment in flag.split(","):
                name, sep, value = (part.strip() for part in assignment.partition("="))
                if not sep or not name or not value:
                    raise ValueError("--tech expects name=value assignments")
                if name in values and values[name] != value:
                    raise ValueError(f"Conflicting --tech values for {name}")
                values[name] = value
        return cls.parse(values)

    def with_aliases(self, *, index_profile: IndexProfile | None = None,
                     protocol: ProtocolVersion | None = None, split: SplitMode | None = None) -> Techniques:
        aliases = {}
        for name, value, allowed in (("index", index_profile, PROFILES), ("protocol", protocol, PROTOCOLS),
                                     ("split", split, SPLIT_MODES)):
            if value is None:
                continue
            if value not in allowed:
                raise ValueError(f"{name} must be one of {', '.join(allowed)}")
            if getattr(self, name) not in ("auto", value):
                raise ValueError(f"Conflicting values for {name} and its alias")
            aliases[name] = value
        return replace(self, **aliases) if aliases else self

    def for_run(self, *, default_index: IndexProfile = "code", default_protocol: ProtocolVersion = "v1",
                multi_agent: bool, qa: bool, regions: int = 0) -> Techniques:
        index = default_index if self.index == "auto" else self.index
        protocol = default_protocol if self.protocol == "auto" else self.protocol
        if self.consult_rounds != "auto" and not multi_agent:
            raise ValueError("consult_rounds requires helper agents (group C)")
        if self.consult == "on" and not multi_agent:
            raise ValueError("consult=on requires helper agents (group C)")
        if self.sweep == "on" and not (qa and multi_agent):
            raise ValueError("sweep=on requires a QA task with helper agents (group C)")
        return replace(
            self, index=index, protocol=protocol,
            consult=_toggle(self.consult, multi_agent and protocol == "v2"),
            sweep=_toggle(self.sweep, multi_agent and qa and regions > SWEEP_MIN_REGIONS),
            verify=_toggle(self.verify, multi_agent or protocol == "v2" or index == "knowledge"),
            global_view=_toggle(self.global_view, index == "knowledge"),
            split=self.split if qa else "auto",
        )

    def automatic_review(self, regions: int) -> bool:
        return self.protocol == "v2" and self.index == "knowledge" and regions > SWEEP_MIN_REGIONS

    def to_dict(self) -> dict[str, str]:
        values = asdict(self)
        # Older result rows omit the new switches when they use their defaults.
        for name in ("recursive", "resolve", "split", "consult_rounds"):
            if values[name] == "auto":
                del values[name]
        return values

    def for_resume(self) -> Techniques:
        return replace(self, split="auto") if self.split == "static" else self


def _toggle(value: Toggle, enabled: bool) -> Toggle:
    return ("on" if enabled else "off") if value == "auto" else value
