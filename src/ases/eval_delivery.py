"""Evidence that the evaluation runner selected the uploaded program."""

import re
from collections.abc import Iterator
from dataclasses import dataclass

SLOT_FIELDS = ("kind", "artifact_kind", "slot", "artifact_type", "type")
# Type names are remote input. Portable diagnostics never copy arbitrary
# identifiers, archive paths, filenames or hashes from the artifact listing.
_PUBLIC_KINDS = frozenset({
    "binary", "binary_file", "cli_binary", "cli", "executable", "file", "agent_binary", "opencode",
    "opencode_binary", "opencode_cli", "package", "agent_package", "cli-package", "source", "source_code",
    "source_package", "archive", "config", "plugin", "bundle", "cli_bundle", "cli_archive",
})


@dataclass(frozen=True)
class ArtifactAPI:
    query: str = ""
    form: str = ""
    listing: bool = False
    documented: bool = False
    path_kind: bool = False
    file_field: str = "file"
    method: str = "POST"
    raw: bool = False
    json_base64: bool = False
    v1: bool = False
    implicit_kind: bool = False

    @property
    def selects_cli(self) -> bool:
        return bool(self.path_kind or self.query or self.form or self.file_field == "cli_package" or self.json_base64)


def artifact_api(schema: dict) -> ArtifactAPI:
    """Choose a version upload contract. Never follow schema URLs."""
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
                   and not item.keys() & {"enum", "const", "anyOf", "oneOf", "pattern", "maxLength", "allOf"}
                   for item in variants)

    def body_schema(upload: dict, media: str) -> dict:
        content = obj(local(upload.get("requestBody")).get("content"))
        return local(obj(content.get(media)).get("schema"))

    def accepts(field: object, value: str) -> bool:
        spec = local(field)
        options = spec.get("enum", [value])
        return spec.get("const", value) == value and isinstance(options, list) and value in options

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
    body = body_schema(upload, "multipart/form-data")
    fields = obj(body.get("properties"))
    form = next((name for name in SLOT_FIELDS if slot(name, fields.get(name))), "")
    response = obj(obj(obj(route.get("get")).get("responses")).get("200"))
    listing = "application/json" in obj(response.get("content"))
    if local(fields.get("cli_package")).get("format") == "binary" and "file" not in fields:
        return ArtifactAPI(query, form, listing, True, file_field="cli_package")
    # A typed download URL is not evidence of a write route. Use only the
    # platform's own API description, never the download URL from an item.
    if not (query or form):
        for path, value in routes.items():
            match = re.fullmatch(base + r"/(?:cli_package|\{(\w+)\})", path)
            if not match:
                continue
            endpoint = obj(value)
            for method in ("post", "put"):
                candidate = obj(endpoint.get(method))
                if not candidate:
                    continue
                path_params = list(parameters(endpoint, candidate))
                if any(p.get("required") and p.get("in") != "path" for p in path_params):
                    continue
                # A free-form {kind} must be shared with the typed download operation
                # and backed by a list we can verify. Never use a free-form {id}.
                shared = listing and isinstance(endpoint.get("get"), dict) and match[1] == "kind"
                if match[1] and not any(p.get("in") == "path" and p.get("name") == match[1]
                                        and slot(match[1], p.get("schema"), explicit=not shared) for p in path_params):
                    continue
                spec = body_schema(candidate, "multipart/form-data")
                file = local(obj(spec.get("properties")).get("file"))
                multipart = file.get("format") == "binary" and spec.get("required", []) in ([], ["file"])
                raw = body_schema(candidate, "application/octet-stream")
                if multipart or raw.get("format") == "binary" and raw.get("type") == "string":
                    return ArtifactAPI(listing=listing, documented=True, path_kind=True,
                                       method=method.upper(), raw=not multipart, file_field="file" if multipart else "")
        # The tuning service also uses JSON for attempt artifacts. Only a
        # version-specific declaration authorizes using that format here.
        for path, value in routes.items():
            if not re.fullmatch(r"(?:/eval)?/api/(?:v1/)?versions/\{\w+\}/artifacts", path):
                continue
            endpoint = obj(value)
            post = obj(endpoint.get("post"))
            spec = body_schema(post, "application/json")
            props = obj(spec.get("properties"))
            names = {"kind", "filename", "content", "encoding", "mime"}
            required = spec.get("required", [])
            if not names <= props.keys() or not isinstance(required, list):
                continue
            if not all(isinstance(k, str) and k in names for k in required):
                continue
            if not slot("kind", props["kind"]) or any(local(props[k]).get("type", "string") != "string" for k in names):
                continue
            if any(p.get("required") and p.get("in") != "path" for p in parameters(endpoint, post)):
                continue
            if not accepts(props["encoding"], "base64") or not accepts(props["mime"], "application/octet-stream"):
                continue
            return ArtifactAPI(listing="get" in endpoint, documented=True, json_base64=True,
                               v1="/api/v1/" in path, file_field="content")
        # Older multipart specs list just 'file'. Request the CLI explicitly,
        # but never treat an undeclared field as proof of CLI support.
        if (not params and not fields.keys() & set(SLOT_FIELDS) and body.get("additionalProperties") is not False
                and (not upload or "multipart/form-data" in obj(local(upload.get("requestBody")).get("content")))):
            return ArtifactAPI(listing=listing, documented=bool(upload), implicit_kind=True)
    return ArtifactAPI(query, form, listing, bool(upload))


def _other_file(kind: str, field: str, item: object, version: dict, sha256: str | None) -> dict:
    """Compare a non-CLI file independently. A byte match cannot grant it CLI status."""
    row = item if isinstance(item, dict) else {}
    digest = row.get("sha256") or row.get("file_sha256")
    size = next((row[key] for key in ("bytes", "file_size", "size", "size_bytes")
                 if type(row.get(key)) is int and row[key] >= 0), None)
    ident = row.get("version_id")
    valid_hash = isinstance(digest, str) and re.fullmatch(r"[0-9a-fA-F]{64}", digest)
    return {"field": field, "kind": kind if kind in _PUBLIC_KINDS else "custom",
            "hash_matches": digest.lower() == sha256 if valid_hash and sha256 else None,
            "size_matches": size == version["file_size"] if size is not None and type(version.get("file_size")) is int else None,
            "version_matches": str(ident) == str(version["id"]) if ident is not None and version.get("id") is not None else None}


def package_evidence(version: dict, *, listing: dict | None = None, sha256: str | None = None) -> tuple[str, list[dict]]:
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
            field = "value"
            kind = item
            if isinstance(item, dict):
                field = next((key for key in SLOT_FIELDS if isinstance(item.get(key), str) and item[key]), "")
                kind = item.get(field) if field else None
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
                if listing is not None and counts["other"] <= 8:
                    listing.setdefault("other_entries", []).append(_other_file(kind, field, item, version, sha256))
        if listing is not None:
            listing.update(shape="list", total=len(rows), **counts)
        if found or known:
            flags.append(found)
    return ("missing" if False in flags else "present" if flags else "unknown"), packages


def package_slot(version: dict) -> str:
    return package_evidence(version)[0]


def matching_binary(state: dict) -> bool:
    """An exact match in the ordinary binary slot never proves runner selection."""
    return any(row["kind"] == "binary" and row["hash_matches"] is True and row["version_matches"] is not False
               and row["size_matches"] is not False for row in state["inventory"].get("other_entries", []))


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


def progress_signature(detail: dict, events: list[dict], attempts: list[dict]) -> dict:
    """Compare locally. Only the changed category may be exposed in a comparison."""
    return {
        "status": detail.get("status"),
        "attempt": (detail.get("resolved_count"), [
            (a.get("id", a.get("attempt_id")), a.get("status"), a.get("resolved"), a.get("agent_exit"))
            for a in attempts]),
        **{key: (detail.get(key), [a.get(key) for a in attempts])
           for key in ("tool_calls", "model_calls", "tokens_total")},
        "event": [[event.get(k) for k in ("event_type", "message", "detail", "msg", "text")] for event in events
                  if str(event.get("event_type") or event.get("type")).lower() not in
                  {"heartbeat", "keepalive", "keep_alive", "ping"}],
    }
