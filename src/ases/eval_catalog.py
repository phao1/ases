"""Choose model suggestions and default programs for platform evaluations."""

from collections.abc import Iterable
from datetime import datetime, timedelta, timezone

from ases.agent_package import is_package_label
from ases.eval_platform import ENGINES

_NO_DATE = datetime.min.replace(tzinfo=timezone.utc)
_ARTIFACT_FIELDS = ("file_path", "file_sha256", "artifact", "artifact_path", "artifacts")


def _date(value: object) -> datetime:
    try:
        if isinstance(value, str):
            date = datetime.fromisoformat(value)
            return date if date.tzinfo else date.replace(tzinfo=timezone.utc)
        if type(value) in {int, float}:
            return datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=value)
    except (ValueError, OverflowError):
        pass
    return _NO_DATE


def _used_at(run: dict) -> datetime:
    return next((date for field in ("started_at", "created_at", "finished_at")
                 if (date := _date(run.get(field))) != _NO_DATE), _NO_DATE)


def engine_name(value: object) -> str:
    name = value.lower() if isinstance(value, str) else ""
    return "claude-code" if name == "cc" else name


def _recent_versions(run: dict) -> tuple[object, object]:
    version = run.get("version")
    if isinstance(version, dict):
        return run.get("version_label") or version.get("label"), run.get("version_id") or version.get("id")
    return run.get("version_label") or version, run.get("version_id")


def _binary_missing(row: dict) -> bool:
    """True when the platform reports upload fields and every one of them is empty."""
    values = [row[key] for key in ("file_size", *_ARTIFACT_FIELDS) if key in row]
    return bool(values) and not any(value.strip() if isinstance(value, str) else value for value in values)


def catalog_defaults(versions: list[dict], history: list[dict], local_models: Iterable[str], *,
                     gateway_models: Iterable[str] = ()) -> dict:
    versions = sorted(
        (row for row in versions if isinstance(row.get("label"), str) and row["label"].strip()),
        key=lambda row: (_date(row.get("created_at")), row["id"] if type(row.get("id")) is int else 0), reverse=True,
    )
    programs, eligible = [], []
    for row in versions:
        program = {key: row[key] for key in ("label", "alias", "engine", "file_size") if key in row}
        if is_package_label(row["label"]):
            program["ases_package"] = True
        if _binary_missing(row):
            program["binary_missing"] = True
        elif not program.get("ases_package"):
            eligible.append(row)
        programs.append(program)
    runs = []
    seen = set()
    for row in sorted(history, key=_used_at, reverse=True):
        registration, evaluation = row.get("id"), row.get("evaluation_id")
        key = ("registration", registration) if type(registration) is int else ("evaluation", evaluation)
        if type(key[1]) is int:
            if key in seen:
                continue
            seen.add(key)
        runs.append(row)
    local = sorted(set(local_models))
    gateway = tuple(gateway_models)
    models, defaults = {}, {}
    for engine in ENGINES:
        available = [row for row in eligible if engine_name(row.get("engine")) in {"", engine}]
        by_label = {row["label"] for row in available}
        by_id = {row["id"]: row["label"] for row in available if type(row.get("id")) is int}
        suggestions: dict[str, dict] = {}
        for row in runs:
            if engine_name(row.get("agent_engine")) not in {"", engine}:
                continue
            label, ref = _recent_versions(row)
            version = label if isinstance(label, str) and label in by_label else by_id.get(ref) if type(ref) is int else None
            if version:
                defaults.setdefault(engine, version)
            model = row.get("model")
            if not isinstance(model, str) or not (model := model.strip()):
                continue
            when = _used_at(row)
            suggestion = suggestions.setdefault(model, {"id": model, "run_count": 0,
                "last_used": when.date().isoformat() if when != _NO_DATE else None, "local": model in local})
            suggestion["run_count"] += 1
        if available:
            defaults.setdefault(engine, available[0]["label"])
        for model_id in gateway:
            model = f"myai/{model_id}" if engine == "opencode" else model_id
            suggestions.setdefault(model, {"id": model, "run_count": 0, "last_used": None, "local": False})
        for model in local:
            suggestions.setdefault(model, {"id": model, "run_count": 0, "last_used": None, "local": True})
        models[engine] = list(suggestions.values())
    return {"models": models, "default_versions": defaults, "model_ids": local, "versions": programs}
