"""Public suite policy. Only the rule, never the platform's membership, lives here."""

from collections.abc import Iterable
from hashlib import sha256
from typing import Literal

Tier = Literal["diagnostic", "split", "holdout", "excluded"]
PRIMARY = "swe-bench-pro-21"
DEMO = "perf-acceptance"
PRO_V2 = "swe-bench-pro-v2-python"
DIAG = PRO_V2 + "#diag"
HOLDOUT = PRO_V2 + "#holdout"
SALT = "ases-pro-v2-python-v1/"
TIERS: dict[str, Tier] = {
    PRIMARY: "diagnostic",
    DEMO: "diagnostic",
    PRO_V2: "split",
    "swe-bench-verified": "holdout",
    "multi-swe-bench-java": "holdout",
    "deepswe": "holdout",
    "swe-bench-pro-v2-go-js": "holdout",
    "vibench-v1": "excluded",
    "zero2repo": "excluded",
    DIAG: "diagnostic",
    HOLDOUT: "holdout",
}
EXCLUDED_REASON = "从空项目/PRD 起步，没有既有知识库可寻址、可切分、可建全局视图，8 项机制全部用不上。"
DEMO_NOTE = "仅用于组织验收演示。题目来源混合，统计结果不作主结论。"


def classify(slug: str) -> Tier:
    return TIERS.get(slug, "excluded")


def exclusion_reason(slug: str) -> str:
    return EXCLUDED_REASON if slug in TIERS else "这套题尚未分级，默认不下发。"


def platform_suite(slug: str) -> str:
    return PRO_V2 if slug in (DIAG, HOLDOUT) else slug


def split_ids(short_ids: Iterable[str]) -> dict[str, list[str]]:
    halves: dict[str, list[str]] = {"diag": [], "holdout": []}
    for task in sorted(short_ids):
        first = sha256((SALT + task).encode("utf-8")).digest()[0]
        halves["holdout" if first % 2 else "diag"].append(task)
    return halves
