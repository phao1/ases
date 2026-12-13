"""Evidence that the evaluation runner selected the uploaded program."""

import re
from collections.abc import Iterator
from dataclasses import dataclass

SLOT_FIELDS = ("kind", "artifact_kind", "slot", "artifact_type", "type")


@dataclass(frozen=True)
class ArtifactAPI:
    query: str = ""
    form: str = ""
    listing: bool = False
    documented: bool = False
    path_kind: bool = False
    file_field: str = "file"


def artifact_api(schema: dict) -> ArtifactAPI:
    """Only use fields advertised on the known upload route. Never follow schema URLs."""
    def obj(value: object) -> dict:
        return value if isinstance(value, dict) else {}

    def local(value: object) -> dict:
        value = obj(value)
        ref = value.get("$ref")
        if isinstance(ref, str) and (match := re.fullmatch(r"#/components/(schemas|parameters|requestBodies)/([^/]+)", ref)):
            section = obj(obj(schema.get("components")).get(match[1]))
            return obj(section.get(match[2]))
        return value

    def slot(name: object, field: object, *, explicit: bool = False) -> bool:
        if name not in SLOT_FIELDS:
            return False
        spec = local(field)
        choices = spec.get("anyOf", spec.get("oneOf"))
        variants = [spec, *(local(item) for item in choices)] if isinstance(choices, list) else [spec]
        return any(item.get("default") == "cli_package" or item.get("const") == "cli_package"
                   or isinstance(item.get("enum"), list) and "cli_package" in item["enum"]
                   or not explicit and name in ("kind", "artifact_kind") and item.get("type") == "string"
                   and item.get("format") != "binary"
                   and not item.keys() & {"enum", "const", "anyOf", "oneOf"}
                   for item in variants)

    def multipart(upload: dict) -> dict:
        content = obj(local(upload.get("requestBody")).get("content"))
        return local(obj(content.get("multipart/form-data")).get("schema"))

    def parameters(route: dict, upload: dict) -> Iterator[dict]:
        for operation in (route, upload):
            if isinstance(operation.get("parameters"), list):
                yield from (local(value) for value in operation["parameters"])

    routes = obj(schema.get("paths"))
    base = r"(?:/eval)?/api/versions/\{\w+\}/artifacts"
    route = next((obj(value) for path, value in routes.items() if re.fullmatch(base, path)), {})
    upload = obj(route.get("post"))
    params = {item["name"]: item.get("schema") for item in parameters(route, upload)
              if upload and item.get("in") == "query" and item.get("name") in SLOT_FIELDS}
    query = next((name for name in SLOT_FIELDS if slot(name, params.get(name))), "")
    body = multipart(upload)
    fields = obj(body.get("properties"))
    form = next((name for name in SLOT_FIELDS if slot(name, fields.get(name))), "")
    response = obj(obj(obj(route.get("get")).get("responses")).get("200"))
    listing = "application/json" in obj(response.get("content"))
    if local(fields.get("cli_package")).get("format") == "binary" and "file" not in fields:
        return ArtifactAPI(query, form, listing, True, file_field="cli_package")
    # A separate POST for a named slot must document both the literal destination
    # and a single binary file. Never substitute a free-form ID or an arbitrary URL.
    if not (query or form):
        for path, value in routes.items():
            match = re.fullmatch(base + r"/(?:cli_package|\{(\w+)\})", path)
            if not match:
                continue
            candidate = obj(obj(value).get("post"))
            spec = multipart(candidate)
            if (local(obj(spec.get("properties")).get("file")).get("format") != "binary"
                    or spec.get("required", []) not in ([], ["file"])):
                continue
            path_params = list(parameters(obj(value), candidate))
            if any(p.get("required") and p.get("in") != "path" for p in path_params):
                continue
            if not match[1] or any(p.get("in") == "path" and p.get("name") == match[1]
                                   and slot(match[1], p.get("schema"), explicit=True) for p in path_params):
                return ArtifactAPI(listing=listing, documented=True, path_kind=True)
    return ArtifactAPI(query, form, listing, bool(upload))


def package_evidence(version: dict, *, listing: dict | None = None) -> tuple[str, list[dict]]:
    """Use the same current entries for the presence check and the digest/size check."""
    def current(item: dict) -> bool:
        return str(item.get("historical", False)).strip().lower() in ("false", "0", "none")

    flags: list[bool] = []
    packages = []
    if type(version.get("has_cli_package")) is bool:
        flags.append(version["has_cli_package"])
    rows = version.get("artifacts")
    for obj in (version, rows):
        if isinstance(obj, dict) and "cli_package" in obj:
            item = obj["cli_package"]
            if isinstance(item, dict) and item and current(item):
                packages.append(item)
            flags.append(bool(item) and (not isinstance(item, dict) or current(item)))
    if isinstance(rows, dict):
        if listing is not None and "cli_package" in rows:
            listing["shape"] = "map"
        rows = next((rows[key] for key in ("items", "data", "results") if isinstance(rows.get(key), list)), None)
    if isinstance(rows, list):
        known, found = True, False
        counts = {"current_cli": 0, "historical_cli": 0, "other": 0, "untyped": 0}
        for item in rows:
            kind = item
            if isinstance(item, dict):
                kind = next((item[key] for key in SLOT_FIELDS if isinstance(item.get(key), str) and item[key]), None)
                if not current(item):
                    if kind == "cli_package":
                        counts["historical_cli"] += 1
                    continue
            if kind == "cli_package":
                found = True
                counts["current_cli"] += 1
                if isinstance(item, dict):
                    packages.append(item)
            elif not isinstance(kind, str) or not kind:
                known = False
                counts["untyped"] += 1
            else:
                counts["other"] += 1
        if listing is not None:
            listing.update(shape="list", total=len(rows), **counts)
        if found or known:
            flags.append(found)
    return ("missing" if False in flags else "present" if flags else "unknown"), packages


def package_slot(version: dict) -> str:
    return package_evidence(version)[0]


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
