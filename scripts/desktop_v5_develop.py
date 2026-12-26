"""Delegate one scoped change. Only read local refs; DSH handles authorized transport."""

from pathlib import Path
import re
import secrets

from scripts import desktop_v5_trees as trees


# No shared entry points, workflow, experiment registration, budget or grading modules.
# The development copy of 08 cannot change the auditor pinned for this cycle.
_MODULES = {
    "01-address": ("core/protocol_run", "core/edit_history", "core/handoff_context"),
    "02-partition": ("core/partition_controls", "index/partition"),
    "03-navigation": ("core/query_navigation", "core/question_split"),
    "04-protocol": ("core/blackboard", "core/handoff", "core/handoff_context"),
    "05-consistency": ("core/protocol_run", "core/blackboard", "core/handoff_context"),
    "06-merge": ("core/answer_review", "core/item_proof"),
    "07-consult": ("core/consult",),
    "08-measurement": ("bench/loop_exposure",),
}


def _sources(direction: str) -> tuple[str, ...]:
    if not isinstance(direction, str) or direction not in _MODULES:
        raise ValueError("unknown_direction")
    return tuple(f"src/ases/{module}.py" for module in _MODULES[direction])


def _check(root: Path, direction: str, expected: str) -> None:
    if trees.revision(root, direction) != expected:
        raise ValueError("head_drift")
    ref = f"refs/remotes/origin/competition/{direction}"
    if trees._git(root / direction, "rev-parse", "--verify", ref, error="missing_competition_ref") != expected:
        raise ValueError("remote_drift")


def request(root: Path, direction: str, base: str) -> dict:
    sources = "、".join(_sources(direction))
    _check(root, direction, base)
    nonce = secrets.token_hex(16)
    prompt = (
        f"只研发 competition/{direction}，nonce={nonce}，base={base}。先核对远端本线、干净工作树及共同起点 "
        "04f18ba，阅读 AGENTS.md、端到端设计与 docs/competition 本线说明。"
        "依据脱敏证据只验证一个通用假设，保留对照臂与注册协议。"
        f"仅可修改 {sources}，另可新增 tests/test_*.py。"
        "不得修改工作流、题目、判分、计量、预算、窗口、模型、并发或当前冻结审计。"
        "用离线隔离测试验证触发、反例和回退，核对差异。"
        "只允许一个以 base 为唯一父的新提交，禁止合并 eval 或其他分支、改写历史、强推和启动评测。"
        "无明确授权不得推送。有授权时仅向本线正常推送一次并读回。"
        "只返回 JSON，字段仅 nonce、base、state、commit。推送并核实成功填 READY_FOR_RETEST 和完整新提交号，"
        "否则填 BLOCKED 和 null。"
    )
    return dict(direction=direction, nonce=nonce, base=base, prompt=prompt)


def _scope(tree: Path, sources: tuple[str, ...], base: str, new: str) -> None:
    changes = trees._git(tree, "diff-tree", "--no-commit-id", "-r", "--no-renames", "--raw", "-z", base, new)
    records = changes.rstrip("\0").split("\0")
    if not changes or len(records) % 2:
        raise ValueError("invalid_change")
    touched = []
    for meta, path in zip(records[::2], records[1::2], strict=True):
        before, after, _, _, status = meta.split()
        if status == "A" and after == "100644" and re.fullmatch(r"tests/test_[A-Za-z0-9_]+\.py", path):
            continue
        if status != "M" or before != ":100644" or after != "100644" or path not in sources:
            raise ValueError("scope_violation")
        touched.append(path)
    if not touched:
        raise ValueError("missing_implementation")
    # Conservative check for common settings inside allowed modules. DSH still
    # reviews semantics and control-arm equivalence before authorizing the push.
    delta = trees._git(tree, "diff", "--no-ext-diff", "--no-textconv", "-U0", base, new, "--", *touched)
    if re.search(r"(?im)^([+-].*\b\w*(budget|window|concurrency|max_tokens|max_steps|model_profile)\w*\b|Binary files )",
                 delta):
        raise ValueError("protected_change")


def receive(root: Path, pending: dict, receipt: dict) -> str:
    if (not isinstance(pending, dict) or not isinstance(receipt, dict)
            or set(receipt) != {"nonce", "base", "state", "commit"}
            or not isinstance(receipt["nonce"], str) or not re.fullmatch("[0-9a-f]{32}", receipt["nonce"])
            or any(receipt[k] != pending.get(k) for k in ("nonce", "base"))):
        raise ValueError("invalid_receipt")
    direction = pending.get("direction")
    sources = _sources(direction)
    base, new = receipt["base"], receipt["commit"]
    if receipt["state"] == "BLOCKED" and new is None:
        _check(root, direction, base)
        return base
    if receipt["state"] != "READY_FOR_RETEST" or not isinstance(new, str) or not re.fullmatch("[0-9a-f]{40}", new):
        raise ValueError("invalid_receipt")
    _check(root, direction, new)
    tree = root / direction
    if trees._git(tree, "rev-list", "-1", "--parents", new).split() != [new, base]:
        raise ValueError("wrong_parent")
    _scope(tree, sources, base, new)
    return new
