"""Validated inputs shared by the comparison CLI and the portal."""

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

from ases.agents.isolation import ISOLATIONS
from ases.agents.kernels import KERNEL_CHOICES
from ases.bench.schema import QA_ONLY_GROUPS
from ases.core.messages import ProtocolVersion
from ases.core.techniques import Techniques
from ases.knowledge import IndexProfile

GROUPS = ("C", "B", "B0", "A", "C1", "R")
SMALL_WINDOW, BIG_WINDOW = 200_000, 1_000_000


@dataclass(frozen=True)
class CompareSpec:
    repo: str
    prompt: str
    mode: Literal["edit", "qa"] = "edit"
    groups: tuple[str, ...] = ("C", "B")
    small_window: int = SMALL_WINDOW
    big_window: int = BIG_WINDOW
    budget_usd: float = 1.0
    ref: str = ""
    test_command: str = ""
    answer_format: str = ""
    concurrency: int = 2
    index_profile: IndexProfile | None = None
    protocol: ProtocolVersion | None = None
    techniques: Techniques | Mapping[str, str] = Techniques()
    kernel: str | None = None
    isolation: str | None = None
    sandbox_tests: bool = False
    model_profile: str | None = None
    model_config: str | None = None

    def __post_init__(self) -> None:
        for name in ("repo", "prompt", "ref", "test_command", "answer_format"):
            value = getattr(self, name)
            if not isinstance(value, str) or "\0" in value:
                raise ValueError(f"{name} must be text")
        if not self.repo.strip():
            raise ValueError("A repository is required")
        if self.ref and (self.ref.startswith("-") or any(c.isspace() for c in self.ref)):
            raise ValueError("Invalid Git ref")
        if self.mode not in ("edit", "qa"):
            raise ValueError("mode must be edit or qa")
        if self.kernel is not None and self.kernel not in KERNEL_CHOICES:
            raise ValueError("Choose a kernel from " + ", ".join(KERNEL_CHOICES))
        if self.isolation is not None and self.isolation not in ISOLATIONS:
            raise ValueError("isolation must be auto, bwrap or none")
        if type(self.sandbox_tests) is not bool:
            raise ValueError("sandbox_tests must be a boolean")
        if self.model_profile is not None and (
            not isinstance(self.model_profile, str) or not self.model_profile.strip() or "\0" in self.model_profile
        ):
            raise ValueError("请选择已配置的模型。")
        if self.model_config is not None and not isinstance(self.model_config, str):
            raise ValueError("请选择门户列出的模型配置文件。")
        if isinstance(self.groups, str):
            groups = [group.strip() for group in self.groups.split(",") if group.strip()]
        elif isinstance(self.groups, (tuple, list)):
            groups = self.groups
        else:
            groups = []
        if "C" not in groups or any(group not in GROUPS for group in groups):
            raise ValueError("Select C and any of B, B0, A, C1, R")
        if self.mode != "qa":
            for group in groups:
                if group in QA_ONLY_GROUPS:
                    raise ValueError(f"{group} is available only for QA")
        object.__setattr__(self, "groups", tuple(dict.fromkeys(groups)))
        techniques = Techniques.parse(self.techniques).with_aliases(index_profile=self.index_profile,
                                                                  protocol=self.protocol)
        resolved = techniques.for_run(multi_agent=True, qa=self.mode == "qa")
        if "C1" in self.groups:
            techniques.for_run(multi_agent=False, qa=self.mode == "qa")
        object.__setattr__(self, "techniques", techniques)
        object.__setattr__(self, "index_profile", resolved.index)
        object.__setattr__(self, "protocol", resolved.protocol)
        if any(type(value) is not int or value < 1 for value in (self.small_window, self.big_window, self.concurrency)):
            raise ValueError("Windows and concurrency must be positive integers")
        if self.small_window > self.big_window:
            raise ValueError("The small window cannot exceed the big window")
        if type(self.budget_usd) not in (int, float) or not 0 <= self.budget_usd < math.inf:
            raise ValueError("The budget must be finite and nonnegative")

    @classmethod
    def parse(cls, fields: Mapping, *, estimate: bool = False) -> "CompareSpec":
        if set(fields) - cls.__dataclass_fields__.keys():
            raise ValueError("Unknown comparison field")
        if "repo" not in fields:
            raise ValueError("A repository is required")
        if estimate:
            fields = {"prompt": "", **fields}
        elif not isinstance(fields.get("prompt"), str) or not fields["prompt"].strip():
            raise ValueError("A task prompt is required")
        return cls(**fields)

    def window(self, group: str) -> int:
        return self.big_window if group in {"B", "B0"} else self.small_window
