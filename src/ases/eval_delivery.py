"""Evidence that the evaluation runner selected the uploaded program."""

import re
from collections.abc import Iterator
from dataclasses import dataclass


@dataclass(frozen=True)
class ArtifactAPI:
    query: str = ""
    form: str = ""
    listing: bool = False
    documented: bool = False


def artifact_api(schema: dict) -> ArtifactAPI:
    """Only use fields advertised on the known upload route. Never follow schema URLs."""
    def obj(value: object) -> dict:
        return value if isinstance(value, dict) else {}

    def local(value: object) -> dict:
        value = obj(value)
        ref = value.get("$ref")
        if isinstance(ref, str) and ref.startswith("#/components/schemas/"):
            schemas = obj(obj(schema.get("components")).get("schemas"))
            return obj(schemas.get(ref.split("/")[-1]))
        return value

    def slot(name: object, field: object) -> bool:
        if name not in ("kind", "artifact_kind"):
            return False
        spec = local(field)
        choices = spec.get("anyOf", spec.get("oneOf"))
        variants = [local(item) for item in choices] if isinstance(choices, list) else [spec]
        return any(item.get("default") == "cli_package" or item.get("const") == "cli_package"
                   or isinstance(item.get("enum"), list) and "cli_package" in item["enum"]
                   or item.get("type") == "string" and "enum" not in item and "const" not in item
                   for item in variants)

    routes = obj(schema.get("paths"))
    route = next((obj(value) for path, value in routes.items()
                  if re.fullmatch(r"(?:/eval)?/api/versions/\{\w+\}/artifacts", path)), {})
    upload = obj(route.get("post"))
    params = upload.get("parameters")
    query = next((item["name"] for item in params if isinstance(item, dict) and item.get("in") == "query"
                  and slot(item.get("name"), item.get("schema"))), "") if isinstance(params, list) else ""
    content = obj(obj(upload.get("requestBody")).get("content"))
    fields = obj(local(obj(content.get("multipart/form-data")).get("schema")).get("properties"))
    form = next((name for name, spec in fields.items() if slot(name, spec)), "")
    response = obj(obj(obj(route.get("get")).get("responses")).get("200"))
    listing = "application/json" in obj(response.get("content"))
    return ArtifactAPI(query, form, listing, bool(upload))


def package_slot(version: dict) -> str:
    """File metadata alone cannot establish that the runner's cli_package slot exists."""
    if type(version.get("has_cli_package")) is bool:
        return "present" if version["has_cli_package"] else "missing"
    if "cli_package" in version:
        return "present" if version["cli_package"] else "missing"
    rows = version.get("artifacts")
    if isinstance(rows, dict):
        if "cli_package" in rows:
            return "present" if rows["cli_package"] else "missing"
        rows = next((rows[key] for key in ("items", "data", "results") if isinstance(rows.get(key), list)), [])
    if isinstance(rows, list):
        kinds = [row.get("kind", row.get("artifact_kind")) if isinstance(row, dict) else row for row in rows
                 if not isinstance(row, dict) or not row.get("historical")]
        if "cli_package" in kinds:
            return "present"
        if all(isinstance(kind, str) for kind in kinds):
            return "missing"
    return "unknown"


def _messages(events: list[dict]) -> Iterator[str]:
    for event in events:
        for key in ("message", "detail", "msg", "text"):
            value = event.get(key)
            if isinstance(value, str):
                yield " ".join(value.lower().split())


def used_local_binary(events: list[dict]) -> bool:
    """A failed download can be retried. Only an explicit switch allows a stop request."""
    return any("bin=<本地 opencode_bin>" in message or "bin=<local opencode_bin>" in message
               or re.search(r"(?:^|[（(，,：: ])(?:回退(?:到)?本地|falling back to (?:local )?) *opencode_bin\b",
                            message) for message in _messages(events))


def runner_fault(events: list[dict]) -> str:
    """Match runner messages, independent of order. A queue or an empty log alone is inconclusive."""
    if any("has no cli_package artifact" in message for message in _messages(events)):
        return "missing_cli_package"
    return "runner_fallback" if used_local_binary(events) else ""


def progress_signature(detail: dict, events: list[dict], attempts: list[dict]) -> list:
    """Ignore heartbeat timestamps when determining whether any useful progress occurred."""
    return [*[detail.get(k) for k in ("status", "resolved_count", "tokens_total", "tool_calls")],
            [[event.get(k) for k in ("event_type", "message", "detail", "msg", "text")] for event in events],
            [[attempt.get(k) for k in ("id", "status", "resolved", "agent_exit", "tokens_total", "tool_calls")]
             for attempt in attempts]]
