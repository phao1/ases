"""Choose model suggestions and default programs from recent platform runs."""

from collections.abc import Iterable
from datetime import datetime, timedelta, timezone

from ases.eval_platform import ENGINES

_NO_DATE = datetime.min.replace(tzinfo=timezone.utc)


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


def catalog_defaults(versions: list[dict], history: list[dict], local_models: Iterable[str]) -> dict:
    versions = sorted(
        (row for row in versions if isinstance(row.get("label"), str) and row["label"].strip()),
        key=lambda row: (_date(row.get("created_at")), row["id"] if type(row.get("id")) is int else 0), reverse=True,
    )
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
    models, defaults = {}, {}
    for engine in ENGINES:
        available = [row for row in versions if engine_name(row.get("engine")) in {"", engine}]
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
        for model in local:
            suggestions.setdefault(model, {"id": model, "run_count": 0, "last_used": None, "local": True})
        models[engine] = list(suggestions.values())
    return {"models": models, "default_versions": defaults, "model_ids": local,
            "versions": [{key: row[key] for key in ("label", "alias", "engine", "file_size") if key in row}
                         for row in versions]}
