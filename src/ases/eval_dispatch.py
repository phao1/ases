"""Local registration of Pro V2 halves and one authorization per logical submission."""

import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from ases import config, eval_holdout as policy, platform
from ases.eval_platform import EvalPlatform, EvalPlatformError
from ases.privacy import SecretRedactor

_SPLIT = "pro-v2-split.json"
_HISTORY = "dispatched.json"
SPLIT_HINT = f"请先运行 ases eval split --suite {policy.PRO_V2}，再选择诊断半份或保留半份。"


def _path(filename: str) -> Path:
    return config.RUNS_DIR / "eval-holdout" / filename


def _write(path: Path, data: object) -> None:
    platform.atomic_write_text(path, json.dumps(data, ensure_ascii=False, sort_keys=True, indent=2) + "\n", mode=0o600)


def _read(path: Path, default: object) -> object:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default
    except (ValueError, RecursionError):
        raise EvalPlatformError(f"{path.name} 无法读取，请先核对本机记录。") from None


def _ids(rows: list[dict]) -> list[str]:
    tasks = [row.get("short_id") for row in rows]
    if not tasks or any(not isinstance(task, str) or not task.isprintable() or not task or task != task.strip()
                        for task in tasks):
        raise EvalPlatformError("平台题单为空或缺少有效 short_id，请检查评测集。")
    if len(set(tasks)) != len(tasks):
        raise EvalPlatformError("平台题目编号重复，无法建立唯一配对。")
    return tasks


def registered_split() -> dict[str, list[str]]:
    missing = object()
    saved = _read(_path(_SPLIT), missing)
    if saved is missing:
        return {}
    if isinstance(saved, dict):
        diag, holdout = saved.get("diag"), saved.get("holdout")
        if isinstance(diag, list) and isinstance(holdout, list):
            ids = diag + holdout
            if (ids and all(isinstance(i, str) and i and i.isprintable() and i.strip() == i for i in ids)
                    and len(set(ids)) == len(ids) and saved == policy.split_ids(ids)):
                return saved
    raise EvalPlatformError(f"{_SPLIT} 与切分规则不符，请人工核对。")


def split(client: EvalPlatform, *, register: bool = False) -> dict[str, list[str]]:
    ids = _ids(client.tasks(policy.PRO_V2))
    path = _path(_SPLIT)
    path.parent.mkdir(parents=True, exist_ok=True)
    with platform.open_locked(path.parent / ".split.lock", "a+b"):
        saved = registered_split()
        if saved:
            previous = set(saved["diag"] + saved["holdout"])
            added, removed = set(ids) - previous, previous - set(ids)
            if added or removed:
                raise EvalPlatformError(f"平台题单已变化，新增 {len(added)} 题，移除 {len(removed)} 题。"
                                        f"未覆盖 {_SPLIT}，请人工核对后决定。", status=409)
            return saved
        if not register:
            raise EvalPlatformError(SPLIT_HINT)
        count = next((row.get("task_count") for row in client.suites() if row["slug"] == policy.PRO_V2), None)
        if count is not None and count != len(ids):
            raise EvalPlatformError(f"题单标有 {count} 题，实际收到 {len(ids)} 题，未登记切分。")
        halves = policy.split_ids(ids)
        _write(path, halves)
        return halves


def task_ids(client: EvalPlatform, slug: str) -> list[str]:
    if slug in (policy.DIAG, policy.HOLDOUT):
        ids = split(client)[slug.partition("#")[2]]
        if not ids:
            raise EvalPlatformError("这半份没有题目，不能按整套题下发。")
        return ids
    return _ids(client.tasks(slug))


def _history() -> list[dict]:
    rows = _read(_path(_HISTORY), [])
    fields = ("suite", "time", "reason", "commit", "id")
    if not isinstance(rows, list) or not all(isinstance(row, dict) and all(
            isinstance(row.get(key), str) and row[key] for key in fields) for row in rows):
        raise EvalPlatformError("保留集下发记录不完整，请先核对 dispatched.json。")
    return rows


_SENSITIVE = re.compile(
    r"://|ases-[a-f0-9]{12}|(?:bearer|basic)\s+\S+|"
    r"""(?:token|password|passwd|pwd|secret|credentials?|api[-_]?key|authorization|cookie)["']?\s*[:=：]""",
    re.I,
)


def _check_reason(reason: str, base_url: str | None = None) -> None:
    if not isinstance(reason, str) or not reason.strip() or len(reason) > 500 or not reason.isprintable():
        raise EvalPlatformError("请填写解锁理由（--reason），限 500 字。")
    redact = SecretRedactor(None, base_url=base_url, credential_fields=True)
    if redact.text(reason) != reason or _SENSITIVE.search(reason):
        raise EvalPlatformError("请勿在解锁理由中填写地址、凭据或版本标签。")


def _public_dispatch(row: dict) -> dict:
    # Older audit files may contain credentials. Keep the original record and confirmation ID.
    try:
        _check_reason(row["reason"])
    except EvalPlatformError:
        return {**row, "reason": "旧记录的理由未通过安全检查，已隐藏"}
    return row


def last_dispatch(slug: str) -> dict | None:
    return next((_public_dispatch(row) for row in reversed(_history()) if row["suite"] == slug), None)


def _check_previous(previous: dict | None, confirmation: str | None) -> None:
    if previous and confirmation != previous["id"]:
        previous = _public_dispatch(previous)
        raise EvalPlatformError(f"上次下发 {previous['suite']} 的时间为 {previous['time']}，"
                                f"理由为「{previous['reason']}」，ASES 提交号为 {previous['commit']}。"
                                f"请刷新后再次确认，命令行需加 --confirm-previous {previous['id']}。", status=409)
    if not previous and confirmation is not None:
        raise EvalPlatformError("未找到对应的上次下发记录，请重新核对。", status=409)


@dataclass(frozen=True)
class Unlock:
    slug: str = ""
    reason: str = ""
    confirm_previous: str | None = None

    @classmethod
    def from_portal(cls, value: object) -> "Unlock":
        if value is None:
            return cls()
        if (not isinstance(value, dict) or value.get("checked") is not True
                or not isinstance(value.get("slug"), str) or not isinstance(value.get("reason"), str)
                or "confirm_previous" in value and not isinstance(value["confirm_previous"], str)
                or value.keys() - {"checked", "slug", "reason", "confirm_previous"}):
            raise EvalPlatformError("请勾选确认框并键入保留集名称。")
        return cls(value["slug"], value["reason"], value.get("confirm_previous"))

    def record(self) -> None:
        """Recheck under a cross-process lock, before the queued job or POST can escape."""
        if not self.slug:
            return
        _check_reason(self.reason)
        path = _path(_HISTORY)
        path.parent.mkdir(parents=True, exist_ok=True)
        with platform.open_locked(path.parent / ".dispatch.lock", "a+b"):
            rows = _history()
            _check_previous(next((r for r in reversed(rows) if r["suite"] == self.slug), None), self.confirm_previous)
            commit = platform.run_git("rev-parse", "--verify", "HEAD", cwd=config.REPO_ROOT,
                                      capture_output=True, encoding="utf-8").stdout.strip()
            if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", commit):
                raise EvalPlatformError("无法确认 ASES 代码提交号，未下发保留集。")
            rows.append({"suite": self.slug, "reason": self.reason.strip(), "commit": commit,
                         "time": datetime.now(UTC).isoformat(), "id": uuid4().hex})
            _write(path, rows)


def authorize(client: EvalPlatform, spec: dict, unlock: Unlock, *, allow_excluded: bool = False) -> str:
    """Check a normalized spec. Freeze a half as an explicit nonempty subset in the job."""
    slug = spec["eval_set"]
    tier = policy.classify(slug)
    if tier == "split":
        raise EvalPlatformError(SPLIT_HINT)
    if tier == "excluded" and not allow_excluded:
        raise EvalPlatformError(policy.exclusion_reason(slug) + "确需下发时请在命令行使用 --allow-excluded。")
    if tier == "holdout":
        if unlock.slug != slug:
            raise EvalPlatformError(f"保留集仅用于最终版本。请勾选并键入题单名，或使用 --unlock-holdout {slug}。")
        _check_previous(last_dispatch(slug), unlock.confirm_previous)
        _check_reason(unlock.reason, client.base_url)
    elif unlock != Unlock():
        raise EvalPlatformError("解锁设置与目标题单不符。")
    if slug in (policy.DIAG, policy.HOLDOUT):
        ids = task_ids(client, slug)
        if set(spec.get("tasks", [])) - set(ids):
            raise EvalPlatformError("所选题目不属于这半份，已停止下发。")
        spec["tasks"] = spec.get("tasks") or ids
    return slug


def suite_choices(suites: list[dict], *, local: bool = True) -> list[dict]:
    """Keep platform metadata separate from the logical choices shown by both forms."""
    choices = []
    for suite in suites:
        slug = suite["slug"]
        row = {key: suite[key] for key in ("slug", "name", "task_count") if key in suite}
        row["tier"] = policy.classify(slug)
        if row["tier"] == "split":
            halves = registered_split()
            if halves:
                for key, label in (("diag", "诊断半份"), ("holdout", "保留半份")):
                    half = slug + "#" + key
                    choices.append({"slug": half, "name": f"{row.get('name') or slug} · {label}",
                                    "tier": policy.classify(half), "task_count": len(halves[key])})
                continue
            row["note"] = SPLIT_HINT
        elif row["tier"] == "excluded":
            row["note"] = policy.exclusion_reason(slug)
        elif slug == policy.DEMO:
            row["note"] = policy.DEMO_NOTE
        choices.append(row)
    if local:
        latest = {entry["suite"]: entry for entry in _history()}
        for row in choices:
            if row["slug"] in latest:
                row["previous"] = _public_dispatch(latest[row["slug"]])
    return choices
