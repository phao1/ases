"""Frozen, paired designs for the company platform's edit tasks."""

import hashlib
import json
import re

from ases import abilities, eval_bundle, eval_dispatch, eval_holdout
from ases.eval_catalog import engine_name
from ases.eval_platform import EvalPlatform, EvalPlatformError

SMALL = 200_000
LARGE = 1_000_000
PILOT_SUITE = eval_holdout.PRIMARY
PAIR_SUITE = eval_holdout.PRIMARY
PAIR_RECIPES = ("paired5", "paired")
ACCEPTANCE = tuple(slug for slug, tier in eval_holdout.TIERS.items() if tier == "holdout")
_ORDER = {
    "map": ("代码地图", "定位符号和调用方，减少找错文件。"),
    "knowledge": ("混合索引与寻址", "检查配置、文档和代码之间的取证是否更完整。"),
    "overview": ("分层全局视图", "比较树形导航与平铺目录的定位效果。"),
    "experts": ("区域专家", "检查跨文件依赖是否更少遗漏。"),
    "board": ("通信协议与共享黑板", "联合切换 v2 消息与共享状态，查看专家证据的传递。"),
    "verify": ("黑板证据核验", "查验核实、驳回及来源变更后的失效。"),
    "consult": ("多轮会商", "检查跨区域前提能否传到下一轮。"),
    "recursive": ("递归拆分", "核对区域数与实际拆分次数，未触发时保留结论。"),
}
RECIPES = {
    "smoke": ("单题联调", 1, 1),
    "quick": ("最小联调", 1, 1),
    "paired5": ("双组试跑", 5, 1),
    "paired": ("双组批量评测", None, 1),
    "pilot": ("首轮试跑", 6, 1),
    "ablation": ("累加式消融", 12, 1),
    "ablation-knockout": ("单关式消融", 12, 1),
    "focus": ("单项复测", 12, 3),
    "repeat": ("开发集复测", None, 3),
    "formal": ("独立验收", None, 3),
}


def default_suite(key: str) -> str:
    if key in ("smoke", "quick"):
        return eval_holdout.DEMO
    return ACCEPTANCE[0] if key == "formal" else PILOT_SUITE


def options(suites: list[dict] | None = None) -> dict:
    counts = {row["slug"]: row.get("task_count") for row in suites or []}
    recipes = []
    for key, (title, limit, rounds) in RECIPES.items():
        suite = default_suite(key)
        count = counts.get(suite)
        n = min(count, limit) if limit and count is not None else count
        arms, _ = _design(key, "board")
        recipes.append({"key": key, "title": title, "limit": limit, "rounds": rounds, "suite": suite,
                        "tier": eval_holdout.classify(suite), "attempts": n * len(arms) * rounds if n else None})
    return {"recipes": recipes,
            "focus": [{"id": key, "title": title} for key, (title, _) in _ORDER.items()],
            "acceptance": ACCEPTANCE, "pair_suite": PAIR_SUITE, "opencode_version": eval_bundle.VERSION}


def _chat_model(model: object) -> bool:
    return (isinstance(model, str) and bool(model.removeprefix("myai/")) and model.isprintable()
            and not model.startswith("myai/myai/")
            and not re.search(r"\s|embedding|rerank|(?:^|[-_/])(embed|tts|asr)(?:$|[-_/])", model, re.I))


def _paired_model(windows: dict[str, int | None]) -> str:
    """Prefer 1M routes. Retain a known smaller route for explicit single-arm checks."""
    candidates = [name for name, size in windows.items()
                  if _chat_model(name) and (size is None or size >= SMALL)]

    def priority(name: str) -> tuple[bool, bool, bool, bool, str]:
        key = name.lower()
        size = windows[name]
        return (size is not None and size < LARGE, size is None, "deepseek-v4.1-flash" not in key,
                not any(tag in key for tag in ("codeagent", "codex", "coder")), key)

    return min(candidates, key=priority, default="")


def catalog(client: EvalPlatform) -> dict:
    """Preview a one-task pair. Upload and dispatch require a separate, explicit POST."""
    suites = eval_dispatch.suite_choices(client.suites())
    windows = dict(client.model_windows())
    source = "gateway"
    if windows:
        model = _paired_model(windows)
    else:
        # Some gateways omit the models endpoint. Only reuse OpenCode routes observed on this platform.
        source = "history"
        try:
            recent = client.recent_runs()
        except EvalPlatformError:
            recent = []
        for row in recent:
            name = row.get("model")
            engine = engine_name(row.get("agent_engine"))
            if row.get("status") in ("done", "partial") and _chat_model(name):
                if engine == "opencode" or (not engine and name.startswith("myai/")):
                    windows.setdefault(name, None)
        model = next(iter(windows), "")
    selection = {"key": "smoke", "suite": default_suite("smoke"), "model": model, "focus": "board",
                 "inferhub": True, "analysis_model": "", "confirmed_capacity": False}
    result = {**options(suites), "suites": suites, "windows": windows, "model_source": source, "defaults": selection}
    if not any(row["slug"] == selection["suite"] for row in suites):
        result["issue"] = f"平台上没有默认评测集 {selection['suite']}。请另选评测集，或点「刷新题目和模型」。"
    elif not model:
        result["issue"] = ("单题联调需要支持 1M 窗口的模型。请点「刷新题目和模型」。" if windows else
                           "暂时没有找到可用模型。请检查平台连接，再点「刷新题目和模型」。")
    elif windows[model] is not None and windows[model] < LARGE:
        result["issue"] = "单题联调需要支持 1M 窗口的模型。请选择其他模型，或切换到仅运行 ASES 200K 的最小联调。"
    else:
        try:
            result["default_plan"] = preview(client, selection, windows=windows)
        except EvalPlatformError as exc:
            result["issue"] = str(exc)
    return result


def _arm(key: str, name: str, selected: list[str], *, native: bool = False, window: int = SMALL,
         knockout: str | None = None) -> dict:
    return {"key": key, "name": name, "abilities": list(abilities.validate(selected, knockout=knockout)),
            **({"knockout": knockout} if knockout else {}),
            "opencode": "native" if native else "scout", "window": window,
            "variant": "baseline" if native else "new"}


def _design(key: str, focus: str) -> tuple[list[dict], list[dict]]:
    if key == "quick":
        arm = _arm("full", "ASES · 200K", list(abilities.ALL))
        return [{**arm, "time_limit_s": 300}], []
    if key == "ablation-knockout":
        arms = [_arm("full", "八项全开", list(abilities.ALL))]
        comparisons = []
        for ability, (_, purpose) in _ORDER.items():
            selected = list(abilities.without(ability))
            disabled = [name for name in _ORDER if name not in selected]
            label = "、".join(_ORDER[name][0] for name in disabled)
            arms.append(_arm("without-" + ability, "关闭" + label, selected, knockout=ability))
            if len(disabled) > 1:
                purpose = "比较这些能力一起关闭后的变化，不能单独判断其中一项的作用。"
            comparisons.append({"key": ability, "name": label, "left": 0, "right": len(arms) - 1,
                                "goal": purpose, "ability": ability, "disabled": disabled})
        return arms, comparisons
    if key in {"ablation", "focus"}:
        # Prefix pairs differ by precisely one switch, even for abilities with dependants.
        arms = [_arm("empty", "基础工具", [])]
        comparisons = []
        for index, (ability, (label, purpose)) in enumerate(_ORDER.items(), 1):
            full = index == len(_ORDER)
            arms.append(_arm("full" if full else ability, "八项全开" if full else f"加入{label}", list(_ORDER)[:index]))
            comparison = {"key": ability, "name": label, "left": index, "right": index - 1,
                          "goal": purpose, "ability": ability}
            if key == "focus" and ability == focus:
                return arms[-2:], [{**comparison, "left": 1, "right": 0}]
            comparisons.append(comparison)
        return arms, comparisons
    arms = [_arm("full", "ASES · 200K", list(abilities.ALL)),
            _arm("large", "OpenCode · 1M", [], native=True, window=LARGE)]
    comparisons = [{"key": "north", "name": "等效能力差", "left": 0, "right": 1,
                    "goal": "95% 区间下限 ≥ −3 个百分点，费用 ≤ 3 倍。下限 > 0 才支持提升。"}]
    if key not in ("formal", "smoke", *PAIR_RECIPES):
        arms.append(_arm("small", "OpenCode · 200K", [], native=True))
        comparisons.extend([
            {"key": "system", "name": "同窗口系统增益", "left": 0, "right": 2,
             "goal": "固定 200K，比较加入 ASES 整套流程后的通过率。"},
            {"key": "window", "name": "窗口增益", "left": 1, "right": 2,
             "goal": "固定 OpenCode，估计从 200K 增至 1M 的收益。"},
        ])
    return arms, comparisons


def _scope(client: EvalPlatform, suite: str, limit: int | None) -> list[str]:
    tasks = eval_dispatch.task_ids(client, suite)
    if limit is None:
        return sorted(tasks)
    # Independent of platform ordering, prior grades, and which abilities are being compared.
    def priority(task: str) -> tuple[bool, bytes]:
        digest = hashlib.sha256(f"ases-dev-v1/{suite}/{task}".encode()).digest()
        return task != "expr-try-catch-errors", digest

    return sorted(tasks, key=priority)[:limit]


def preview(client: EvalPlatform, selection: dict, *, windows: dict[str, int | None] | None = None) -> dict:
    allowed = {"key", "suite", "model", "focus", "inferhub", "analysis_model", "confirmed_capacity",
               "batch", "max_retries"}
    if not isinstance(selection, dict) or selection.keys() - allowed:
        raise EvalPlatformError("实验选项包含未知字段。")
    key, suite, model = (selection.get(field) for field in ("key", "suite", "model"))
    if not isinstance(key, str) or key not in RECIPES:
        raise EvalPlatformError("请选择实验方案。")
    formal = key == "formal"
    if "suite" not in selection:
        suite = default_suite(key)
    batch = selection.get("batch", False)
    retries = selection.get("max_retries", 2)
    if type(batch) is not bool or type(retries) is not int or not 0 <= retries < 2**63:
        raise EvalPlatformError("补包重试次数须为非负整数。")
    if not isinstance(suite, str) or not suite.strip() or suite != suite.strip():
        raise EvalPlatformError("请选择评测集。")
    tier = eval_holdout.classify(suite)
    if tier == "excluded":
        raise EvalPlatformError(eval_holdout.exclusion_reason(suite))
    if tier == "split":
        raise EvalPlatformError(eval_dispatch.SPLIT_HINT)
    if formal != (tier == "holdout"):
        raise EvalPlatformError("独立验收只用保留集，开发实验请选择诊断集。")
    if (not isinstance(model, str) or not model or not model.isprintable() or any(char.isspace() for char in model)
            or model == "myai/" or model.startswith("myai/myai/")):
        raise EvalPlatformError("请选择同一款可用的网关模型。")
    focus = selection.get("focus", "board")
    if not isinstance(focus, str) or focus not in _ORDER:
        raise EvalPlatformError("请选择要复测的能力。")
    analysis_model = selection.get("analysis_model", "")
    if (any(type(selection.get(field, False)) is not bool for field in ("confirmed_capacity", "inferhub"))
            or not isinstance(analysis_model, str) or len(analysis_model) > 256 or not analysis_model.isprintable()):
        raise EvalPlatformError("请检查窗口确认和分析模型设置。")
    title, limit, rounds = RECIPES[key]
    arms, comparisons = _design(key, focus)
    requested = max(arm["window"] for arm in arms)
    bare = model.removeprefix("myai/")
    if windows is None:
        windows = client.model_windows()
    if windows and bare not in windows and f"myai/{bare}" not in windows:
        raise EvalPlatformError("模型已不在网关清单中，请刷新并重新选择。")
    capacity = windows.get(bare) or windows.get(f"myai/{bare}")
    if capacity and capacity < requested:
        raise EvalPlatformError(f"网关公布的模型上限为 {capacity:,}，本实验需要至少 {requested:,} token。")
    verified = bool(capacity or selection.get("confirmed_capacity"))
    tasks = _scope(client, suite, limit)
    blocked = ""
    if formal:
        info = next((s for s in eval_dispatch.suite_choices(client.suites()) if s["slug"] == suite), None)
        if not info or len(tasks) < 30 or info.get("task_count") not in (None, len(tasks)):
            blocked = "验收需完整题单且至少 30 题，请确认平台返回全部题目。"
        elif not verified:
            blocked = "请核实所选网关模型支持 1M 上下文后再启动验收。"
    inferhub = not formal and selection.get("inferhub", False)
    plan = {"key": key, "title": title + (f" · {_ORDER[focus][0]}" if key == "focus" else ""),
            "revision": 1, "formal": formal, "eval_set": suite, "model": f"myai/{bare}",
            "opencode_version": eval_bundle.VERSION, "arms": arms, "comparisons": comparisons,
            "tasks": tasks, "repeats": list(range(1, rounds + 1)), "attempts": len(arms) * len(tasks) * rounds,
            "baseline_verified": verified, "capacity": capacity, "requested_window": requested,
            "inferhub": inferhub, "analysis_model": analysis_model.strip() if inferhub else "", "blocked": blocked}
    if batch or key in PAIR_RECIPES:
        plan.update(batch=True, max_retries=retries)
    encoded = json.dumps([client.base_url, plan], ensure_ascii=False, sort_keys=True)
    plan["digest"] = hashlib.sha256(encoded.encode()).hexdigest()
    plan["tier"] = tier  # Derived display metadata. Preserve existing smoke retry digests.
    return plan
