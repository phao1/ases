import json
import sqlite3
import time
import zipfile
from hashlib import sha256
from io import BytesIO
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
from urllib.request import Request

import pytest

from ases import abilities, agent_package, cli, eval_delivery, eval_program, eval_tasks
from ases.eval_mock import MockEvalPlatform
from ases.eval_platform import EvalPlatform, EvalPlatformError, platform_url
from ases.eval_tasks import EvalTasks

_SUITE = "swe-bench-pro-21"
_TASK = "pro-21-01"


def _submission(**overrides):
    return {"program": "ases", "agent_engine": "opencode", "eval_set": _SUITE,
            "model": "myai/deepseek-v3.2", "tasks": [_TASK], **overrides}


class PlatformStub:
    """Pass HTTP requests to the demo platform in memory, including the multipart body."""

    def __init__(self, address="http://first.example.invalid/eval", *, faults="no-versions"):
        self.now = 1000.0
        self.mock = MockEvalPlatform(clock=lambda: self.now, faults=faults)
        self.client = EvalPlatform(address, timeout_s=11)
        self.client._opener = self
        self.calls: list[tuple[str, str, float]] = []
        self.run_payloads: list[dict] = []
        self.reports_hash = True

    def open(self, request: Request, *, timeout: float) -> BytesIO:
        url = urlsplit(request.full_url)
        path = url.path.removeprefix("/eval")
        self.calls.append((request.get_method(), path, timeout))
        status, body = self.respond(path, parse_qs(url.query), request)
        raw = body if isinstance(body, bytes) else (body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)).encode()
        response = BytesIO(raw)
        if status >= 400:
            raise HTTPError(request.full_url, status, "Fixture response", {}, response)
        response.status = status
        response.headers = {"Content-Length": str(len(raw))}
        return response

    def respond(self, path: str, query: dict, request: Request) -> tuple[int, object]:
        if request.data is None:
            status, body = self.mock._get(path, query, empty=False)
            if path == "/api/versions" and not self.reports_hash:
                body = [{key: value for key, value in row.items() if key != "file_sha256"} for row in body]
            return status, body
        raw = request.data if isinstance(request.data, bytes) else b"".join(request.data)
        if request.get_method() == "PATCH":
            return self.mock._patch(path, raw)
        if path == "/api/runs":
            self.run_payloads.append(json.loads(raw))
        status, body = self.mock._post(path, raw, request.get_header("Content-type"))
        if path.endswith("/artifacts") and not self.reports_hash:
            body.pop("sha256", None)
        return status, body


@pytest.fixture
def platform(monkeypatch):
    stub = PlatformStub()
    monkeypatch.setattr(eval_tasks, "time", lambda: stub.now)
    return stub


@pytest.fixture
def packages(tmp_path, monkeypatch):
    runtime = tmp_path / "runtime"
    program = b"fake Linux runtime"
    runtime.write_bytes(program)
    sources = tmp_path / "ases"
    sources.mkdir()
    source = sources / "version.py"
    source.write_text("VALUE = 'launch'\n", encoding="utf-8")
    builds = []
    build = agent_package.build

    def small_build(directory, *, abilities=None):
        package = build(directory, runtime=runtime, runtime_sha256=sha256(program).hexdigest(), sources=sources,
                        abilities=abilities)
        builds.append(package)
        return package

    monkeypatch.setattr(agent_package, "build", small_build)
    return source, builds


def _settle(tasks, limit=30):
    for _ in range(limit):
        if not tasks.sync_once():
            return
    pytest.fail("Unexpected repeated synchronization at the same time")


@pytest.mark.parametrize("body,missing", [
    ({"code": "missing_cli_package"}, True), ({"detail": {"code": "missing_cli_package"}}, True),
    ({"detail": "missing_cli_package"}, True), (b"missing_cli_package", True),
    ({"code": "invalid_model", "detail": "missing_cli_package"}, False),
    ({"detail": "invalid model missing_cli_package"}, False),
])
def test_missing_package_requires_unambiguous_rejection(platform, body, missing):
    platform.respond = lambda *args: (422, body)
    with pytest.raises(EvalPlatformError) as error:
        platform.client.submit({"eval_set": _SUITE, "version": "v", "agent_engine": "opencode", "model": "demo"})
    assert eval_program.missing_cli_rejection(error.value) is missing


def test_launch_snapshots_sources_and_posts_the_exact_run_payload(tmp_path, platform, packages):
    source, builds = packages
    tasks = eval_tasks.EvalTasks(tmp_path / "eval.sqlite3", platform.client)
    job = tasks.submit(_submission(label="试跑", kind="tuning", variant="new", start_judge=True))
    package, = builds
    assert package.path.parent == tmp_path / "agent-packages"
    assert not platform.calls
    snapshot = tasks.get(job)
    assert snapshot["spec"]["version"] == package.label
    assert snapshot["spec"]["sha256"] == package.sha256 and snapshot["spec"]["program"] == "ases"
    assert snapshot["status"] == tasks.history()[0]["status"] == "uploading"
    assert snapshot["rounds"][0]["phase"] == "upload"
    source.write_text("VALUE = 'edited'\n", encoding="utf-8")

    assert tasks.sync_once()
    assert tasks.get(job)["rounds"][0]["phase"] == "queued"
    assert platform.calls == [("GET", "/api/versions", 11), ("POST", "/api/versions", 11),
                              ("GET", "/openapi.json", 3), ("POST", "/api/versions/1/artifacts", 120),
                              ("GET", "/api/versions", 11)]
    binary = platform.mock.uploads[1]
    assert sha256(binary).hexdigest() == package.sha256 == platform.mock.versions[0]["file_sha256"]
    with zipfile.ZipFile(BytesIO(binary)) as archive:
        assert archive.read("ases/version.py") == b"VALUE = 'launch'\n"
    assert tasks.sync_once()
    assert platform.run_payloads == [{"eval_set": _SUITE, "version": package.label, "agent_engine": "opencode",
                                      "model": "myai/deepseek-v3.2", "label": f"试跑-{job}-r1", "repeats": [1],
                                      "tasks": [_TASK], "kind": "tuning", "variant": "new", "start_judge": True}]
    _settle(tasks)
    platform.now += 15
    _settle(tasks)
    result = tasks.get(job)
    assert result["status"] == "done"
    assert result["rounds"][0]["attempts"][0]["task"]["short_id"] == _TASK


def test_older_platform_reuses_rounds_across_restart_but_a_new_job_gets_a_new_version(tmp_path, platform, packages, monkeypatch):
    platform.reports_hash = False
    path = tmp_path / "eval.sqlite3"
    tasks = eval_tasks.EvalTasks(path, platform.client)
    first = tasks.submit(_submission(repeats=[1, 2]))
    another_worker = eval_tasks.EvalTasks(path, platform.client)
    respond = platform.respond

    def check_concurrent_claim(path, query, request):
        if path.endswith("/artifacts"):
            assert tasks.get(first)["rounds"][0]["phase"] == "upload"
            assert not another_worker.sync_once()
        return respond(path, query, request)

    monkeypatch.setattr(platform, "respond", check_concurrent_claim)
    assert tasks.sync_once()
    monkeypatch.setattr(platform, "respond", respond)
    restarted = eval_tasks.EvalTasks(path, platform.client)
    _settle(restarted)
    assert platform.mock.upload_posts == len(platform.mock.versions) == 1
    assert [run["version"] for run in platform.run_payloads] == [restarted.get(first)["spec"]["version"]] * 2
    second = restarted.submit(_submission(label="第二次"))
    _settle(restarted)
    assert platform.mock.upload_posts == len(platform.mock.versions) == 2
    assert len(platform.run_payloads) == 3
    assert restarted.get(first)["spec"]["sha256"] != restarted.get(second)["spec"]["sha256"]
    assert platform.run_payloads[0]["version"] != platform.run_payloads[2]["version"]

    other = PlatformStub("http://second.example.invalid/eval")
    restarted.set_client(other.client)
    restarted.submit(_submission())
    _settle(restarted)
    assert other.mock.upload_posts == 1


@pytest.mark.parametrize("operation", ["register", "upload", "crash"])
def test_interrupted_upload_phase_retries_without_duplicate_posts(tmp_path, platform, packages, monkeypatch, operation):
    path = tmp_path / "eval.sqlite3"
    tasks = eval_tasks.EvalTasks(path, platform.client)
    job = tasks.submit(_submission())
    respond = platform.respond
    dropped = False

    class WorkerExit(BaseException):
        pass

    def interrupt(path, query, request):
        nonlocal dropped
        response = respond(path, query, request)
        target = "/api/versions" if operation == "register" else "/api/versions/1/artifacts"
        if not dropped and request.get_method() == "POST" and path == target:
            dropped = True
            if operation == "crash":
                raise WorkerExit
            raise TimeoutError
        return response

    monkeypatch.setattr(platform, "respond", interrupt)
    if operation == "crash":
        with pytest.raises(WorkerExit):
            tasks.sync_once()
        delay = 900
    else:
        assert tasks.sync_once()
        message = tasks.get(job)["rounds"][0]["error"]
        assert "超时" in message and "发起结果可能未知" not in message
        delay = 30
    tasks = eval_tasks.EvalTasks(path, platform.client)
    assert tasks.get(job)["rounds"][0]["phase"] == "upload"
    platform.now += delay - 1
    assert not tasks.sync_once()
    platform.now += 1
    _settle(tasks)
    assert sum(method == "POST" and path == "/api/versions" for method, path, _ in platform.calls) == 1
    assert platform.mock.upload_posts == 1
    assert len(platform.run_payloads) == 1
    assert tasks.get(job)["rounds"][0]["error"] == ""


def test_registration_conflict_looks_up_the_version_again(tmp_path, platform, packages, monkeypatch):
    respond = platform.respond

    def conflict(path, query, request):
        result = respond(path, query, request)
        if path == "/api/versions" and request.get_method() == "POST":
            return 409, {"detail": "此版本已登记"}
        return result

    monkeypatch.setattr(platform, "respond", conflict)
    tasks = eval_tasks.EvalTasks(tmp_path / "eval.sqlite3", platform.client)
    tasks.submit(_submission())
    assert tasks.sync_once()
    assert [(method, path) for method, path, _ in platform.calls] == [
        ("GET", "/api/versions"), ("POST", "/api/versions"), ("GET", "/api/versions"),
        ("GET", "/openapi.json"), ("POST", "/api/versions/1/artifacts"), ("GET", "/api/versions"),
    ]
    assert tasks.sync_once() and len(platform.run_payloads) == 1


@pytest.mark.parametrize("where", ["version", "receipt"])
def test_upload_rejects_mismatched_platform_hashes(tmp_path, platform, packages, monkeypatch, where):
    tasks = eval_tasks.EvalTasks(tmp_path / "eval.sqlite3", platform.client)
    job = tasks.submit(_submission())
    label = tasks.get(job)["spec"]["version"]
    other_hash = "f" * 64
    if where == "version":
        platform.mock.versions.append({"id": 1, "label": label, "engine": "opencode", "file_sha256": other_hash})
    else:
        respond = platform.respond

        def bad_hash(path, query, request):
            status, result = respond(path, query, request)
            if path.endswith("/artifacts"):
                result["sha256"] = other_hash
            return status, result

        monkeypatch.setattr(platform, "respond", bad_hash)
    assert tasks.sync_once()
    result = tasks.get(job)
    assert result["status"] == "failed" and result["rounds"][0]["phase"] == "rejected"
    assert label not in result["rounds"][0]["error"] and "校验值" in result["rounds"][0]["error"]
    assert label not in result["title"] and label not in tasks.history()[0]["title"]
    assert platform.mock.upload_posts == (where == "receipt")
    assert not tasks.sync_once() and not platform.run_payloads


@pytest.mark.parametrize("repair", [True, False])
def test_missing_slot_overrides_matching_version_hash_before_submission(tmp_path, platform, packages, monkeypatch, repair):
    tasks = EvalTasks(tmp_path / "db", platform.client)
    job = tasks.submit(_submission())
    package, = packages[1]
    platform.mock.versions.append({"id": 1, "label": package.label, "engine": "opencode",
                                   "file_size": package.path.stat().st_size, "file_sha256": package.sha256})
    respond = platform.respond

    def with_listing(path, query, request):
        if path == "/openapi.json":
            route = {"get": {"responses": {"200": {"content": {"application/json": {}}}}}}
            return 200, {"paths": {"/api/versions/{id}/artifacts": route}}
        if path.endswith("/artifacts") and request.get_method() == "GET":
            return 200, {"artifacts": [{"kind": "cli_package", "historical": not (repair and platform.mock.upload_posts)}]}
        return respond(path, query, request)

    monkeypatch.setattr(platform, "respond", with_listing)
    _settle(tasks)
    row, = tasks.get(job)["rounds"]
    assert platform.mock.upload_posts == 1
    assert len(platform.run_payloads) == int(repair)
    if repair:
        assert row["delivery"]["slot"] == "present" and row["delivery"]["source"] == "upload"
        assert row["delivery"]["listing"] and row["delivery"]["receipt_hash"]
    else:
        assert row["phase"] == "rejected" and "cli_package" in row["error"]
        assert row["delivery"]["blocked"] and row["delivery"]["hash_matches"]
        assert row["delivery"]["inventory"]["historical_cli"] == 1


@pytest.mark.parametrize("listing,expected", [
    ([], {"total": 0, "other": 0}),
    ([{"kind": "private-name", "path": "private-path"}], {"total": 1, "other": 1}),
    ([{"not_kind": "private-name"}], {"total": 1, "untyped": 1}),
    (None, {"http_status": 404}),
])
def test_verified_file_with_unavailable_cli_stops_before_run_and_preserves_reason(
        tmp_path, platform, packages, monkeypatch, listing, expected):
    tasks = EvalTasks(tmp_path / "db", platform.client)
    job = tasks.submit(_submission())
    respond = platform.respond

    def route(path, query, request):
        if path == "/openapi.json":
            route = {"post": {"requestBody": {"content": {"multipart/form-data": {}}}},
                     "get": {"responses": {"200": {"content": {"application/json": {}}}}}}
            return 200, {"paths": {"/api/versions/{ref}/artifacts": route}}
        if path.endswith("/artifacts") and request.get_method() == "GET":
            return (404, {}) if listing is None else (200, {"artifacts": {"items": listing}})
        return respond(path, query, request)

    monkeypatch.setattr(platform, "respond", route)
    _settle(tasks)
    row, = tasks.get(job)["rounds"]
    state = row["delivery"]
    assert row["phase"] == "rejected" and not row["evaluation_id"] and not platform.run_payloads
    assert state["blocked"] and state["documented"] and state["listing"] and not state["form"] and not state["query"]
    assert state["hash_matches"] and state["receipt_hash"] and state["cli_hash_matches"] is None
    assert state["slot"] == ("unknown" if listing is None or expected.get("untyped") else "missing")
    assert expected.items() <= state["inventory"].items() and "private-" not in json.dumps(state)


def test_matching_binary_in_wrong_slot_never_counts_as_cli_and_can_recheck_after_repair(
        tmp_path, platform, packages, monkeypatch):
    tasks = EvalTasks(tmp_path / "db", platform.client)
    job = tasks.submit(_submission())
    package, = packages[1]
    respond = platform.respond
    item = {"kind": "binary", "file_sha256": package.sha256, "bytes": package.path.stat().st_size,
            "filename": "private", "version_id": 1}

    def route(path, query, request):
        if path == "/openapi.json":
            return 200, {"paths": {"/api/versions/{id}/artifacts": {
                "post": {"requestBody": {"content": {"multipart/form-data": {}}}},
                "get": {"responses": {"200": {"content": {"application/json": {}}}}}}}}
        if path.endswith("/artifacts") and request.get_method() == "GET":
            return 200, [item]
        return respond(path, query, request)

    monkeypatch.setattr(platform, "respond", route)
    _settle(tasks)
    recorded = tasks.get(job)["rounds"][0]["delivery"]
    assert recorded["blocked"] and recorded["hash_matches"] and recorded["slot"] == "missing"
    assert recorded["cli_hash_matches"] is None
    assert recorded["inventory"]["other_entries"] == [
        {"kind": "binary", "field": "kind", "hash_matches": True, "size_matches": True, "version_matches": True}]
    assert "private" not in json.dumps(recorded) and package.sha256 not in json.dumps(recorded)
    platform.calls.clear()
    assert tasks.inspect_delivery(job, 1)["slot"] == "missing"
    # Recheck the saved package itself. A new submission would build a different one.
    with pytest.raises(EvalPlatformError, match="未重复上传"):
        eval_program.ensure_version(platform.client, package, confirmed_ref="")
    item["kind"] = "cli_package"
    current = tasks.inspect_delivery(job, 1)
    assert current["slot"] == "present" and current["cli_hash_matches"]
    audit = {}
    assert eval_program.ensure_version(platform.client, package, confirmed_ref="", audit=audit) == "1"
    assert audit["source"] == "reuse"
    assert tasks.get(job)["rounds"][0]["delivery"] == recorded
    assert all(verb == "GET" for verb, _, _ in platform.calls)
    assert not tasks.sync_once() and not platform.run_payloads and platform.mock.upload_posts == 1
    with pytest.raises(EvalPlatformError):
        tasks.round_connection(job, 1)
    with pytest.raises(EvalPlatformError):
        tasks.inspect_delivery(job, 2)


@pytest.mark.parametrize("method,raw", [("POST", False), ("PUT", False), ("PUT", True), ("POST", True)])
def test_repair_only_the_named_cli_and_verify_before_dispatch(tmp_path, platform, packages, monkeypatch, method, raw):
    tasks = EvalTasks(tmp_path / "db", platform.client)
    job = tasks.submit(_submission())
    package, = packages[1]
    payload = package.path.read_bytes()
    platform.mock.versions.append({"id": 1, "label": package.label, "engine": "opencode",
                                   "file_size": len(payload), "file_sha256": package.sha256})
    listing = {"version_id": 1, "ref": "1", "label": package.label, "items": [
        {"kind": "binary", "filename": "fixture", "sha256": package.sha256, "size": len(payload),
         "mime": "application/octet-stream", "download": "https://other.invalid/api/versions/1/artifacts/binary"}]}
    base = "/api/versions/{ref}/artifacts"
    route = "/api/versions/1/artifacts"
    file = {"type": "string", "format": "binary"}
    form = {"multipart/form-data": {"schema": {"required": ["file"], "properties": {"file": file}}}}
    upload = {"requestBody": {"content": {"application/octet-stream": {"schema": file}} if raw else form}}
    schema = {"paths": {
        base: {"get": {"responses": {"200": {"content": {"application/json": {}}}}},
               "post": {"requestBody": {"content": form}}},
        base + "/{kind}": {"get": {"description": "Download"}, method.lower(): upload, "parameters": [
            {"name": "kind", "in": "path", "required": True, "schema": {"type": "string"}}]}}}
    respond = platform.respond
    actions = []

    def service(path, query, request):
        assert urlsplit(request.full_url).hostname == "first.example.invalid"
        if path == "/openapi.json":
            return 200, schema
        if path == route:
            assert request.get_method() == "GET"
            actions.append("list")
            return 200, listing
        if path.startswith(route + "/"):
            assert path == route + "/cli_package" and request.get_method() == method
            content = b"".join(request.data)
            assert int(request.get_header("Content-length")) == len(content)
            if raw:
                assert content == payload and request.get_header("Content-type") == "application/octet-stream"
            else:
                assert content.count(payload) == 1 and b'name="file"' in content
            actions.append("upload")
            entry = {"kind": "cli_package", "size": len(payload), "sha256": package.sha256}
            listing["items"].append(entry)
            return (204, "") if raw else (201, entry)
        if path == "/api/runs" and request.get_method() == "POST":
            actions.append("dispatch")
        return respond(path, query, request)

    monkeypatch.setattr(platform, "respond", service)
    _settle(tasks)
    state = tasks.get(job)["rounds"][0]["delivery"]
    assert state["slot"] == "present" and state["cli_hash_matches"] and state["inventory"]["other"] == 1
    assert actions == ["list", "upload", "list", "dispatch"]
    assert len(platform.run_payloads) == 1


@pytest.mark.parametrize("method,field,constraint", [
    ("get", "kind", {}), ("put", "id", {}), ("post", "kind", {"enum": ["binary"]}),
    ("put", "kind", {"pattern": "^binary$"}),
])
def test_download_or_incompatible_write_never_selects_cli(method, field, constraint):
    base = "/api/versions/{ref}/artifacts"
    data = {"application/octet-stream": {"schema": {"type": "string", "format": "binary"}}}
    endpoint = {"get": {}, "parameters": [
        {"name": field, "in": "path", "required": True, "schema": {"type": "string", **constraint}}]}
    if method != "get":
        endpoint[method] = {"requestBody": {"content": data}}
    schema = {"paths": {
        base: {"get": {"responses": {"200": {"content": {"application/json": {}}}}}},
        base + "/{" + field + "}": endpoint}}
    api = eval_delivery.artifact_api(schema)
    assert api.listing and not api.selects_cli


@pytest.mark.parametrize("mismatch", [{"version_id": 2}, {"label": "unrelated"}])
def test_check_artifact_list_identity_before_using_children(tmp_path, platform, packages, monkeypatch, mismatch):
    tasks = EvalTasks(tmp_path / "db", platform.client)
    job = tasks.submit(_submission())
    package, = packages[1]
    monkeypatch.setattr(platform.client, "artifact_contract", lambda: eval_delivery.ArtifactAPI(listing=True))
    monkeypatch.setattr(platform.client, "version_artifacts", lambda ref: {
        "version_id": 1, "label": package.label, "items": [{"kind": "cli_package", "sha256": package.sha256}], **mismatch})
    _settle(tasks)
    assert not platform.run_payloads and tasks.get(job)["rounds"][0]["delivery"]["version_conflict"]


@pytest.mark.parametrize("verified", [True, False])
def test_binary_receipt_requires_independent_cli_proof(tmp_path, platform, packages, monkeypatch, verified):
    tasks = EvalTasks(tmp_path / "db", platform.client)
    job = tasks.submit(_submission())
    package, = packages[1]
    respond = platform.respond

    def service(path, query, request):
        status, body = respond(path, query, request)
        if path.endswith("/artifacts"):
            body["kind"] = "binary"
            item = {"kind": "cli_package"}
            if verified:
                item["sha256"] = package.sha256
            platform.mock.versions[0]["artifacts"] = [body, item]
        return status, body

    monkeypatch.setattr(platform, "respond", service)
    _settle(tasks)
    assert len(platform.run_payloads) == int(verified)
    assert tasks.get(job)["rounds"][0]["delivery"]["receipt_slot"] == "binary"
    if not verified:
        # Exercise a retry with the already registered binary.
        monkeypatch.setattr(agent_package, "build", lambda directory: package)
        retry = tasks.submit(_submission())
        _settle(tasks)
        assert tasks.get(retry)["rounds"][0]["phase"] == "rejected" and not platform.run_payloads


def test_unrelated_metadata_is_bounded_and_cannot_change_program_identity(platform):
    digest = "a" * 64
    item = {"type": "private", "size": 5, "version_id": 2, "sha256": "b" * 64}
    rows = [{**item, "historical": True}, "binary", *([item] * 12),
            {"kind": "cli_package", "version_id": 1, "bytes": 6, "sha256": digest}]
    result = eval_program.inspection(platform.client, {"id": 1, "file_size": 6, "artifacts": rows}, digest)
    assert result["slot"] == "present" and result["cli_hash_matches"] and result["hash_matches"]
    assert not result["version_conflict"] and not result["size_conflict"]
    inventory = result["inventory"]
    assert inventory["other"] == 13 and len(inventory["other_entries"]) == 8
    assert inventory["other_entries"][0]["hash_matches"] is None
    assert inventory["other_entries"][1] == {"kind": "custom", "field": "type", "hash_matches": False,
                                              "size_matches": False, "version_matches": False}
    assert "private" not in json.dumps(result)


@pytest.mark.parametrize("receipt", [{"kind": "other"}, {"version_id": 42},
                                      {"cli_package": {"sha256": "0" * 64}}])
def test_wrong_upload_receipt_is_blocked_even_when_file_matches(tmp_path, platform, packages, monkeypatch, receipt):
    tasks = EvalTasks(tmp_path / "db", platform.client)
    job = tasks.submit(_submission())
    respond = platform.respond

    def route(path, query, request):
        status, body = respond(path, query, request)
        if path.endswith("/artifacts"):
            body.update(receipt)
        return status, body

    monkeypatch.setattr(platform, "respond", route)
    _settle(tasks)
    row, = tasks.get(job)["rounds"]
    assert row["delivery"]["blocked"] and not platform.run_payloads and row["phase"] == "rejected"


@pytest.mark.parametrize("wrong", [{"id": 2}, {"file_size": 42}, {"file_sha256": "a" * 64},
                                   {"has_cli_package": False}, {"artifacts": []},
                                   {"cli_package": {"sha256": "a" * 64}},
                                   {"has_cli_package": True, "artifacts": {"items": []}},
                                   {"artifacts": {"items": [{"kind": "cli_package", "version_id": 3}]}},
                                   {"artifacts": {"data": [{"kind": "cli_package", "historical": "false", "sha256": "bad"}]}},
                                   {"artifacts": [{"kind": "cli_package", "bytes": 42}]}])
def test_receipt_does_not_override_bad_version_readback(tmp_path, platform, packages, monkeypatch, wrong):
    tasks = EvalTasks(tmp_path / "db", platform.client)
    job = tasks.submit(_submission())
    respond = platform.respond

    def corrupt(path, query, request):
        status, result = respond(path, query, request)
        if path.endswith("/artifacts"):
            platform.mock.versions[0].update(wrong)
        return status, result

    monkeypatch.setattr(platform, "respond", corrupt)
    _settle(tasks)
    assert platform.mock.upload_posts == 1 and not platform.run_payloads
    assert tasks.get(job)["rounds"][0]["phase"] == "rejected"


def test_streaming_upload_obeys_only_declared_kind_fields(platform, tmp_path, monkeypatch):
    file = tmp_path / "binary"
    file.write_bytes(b"opaque program data")
    schema = {"$ref": "#/components/schemas/Upload"}
    upload = {"parameters": [{"name": "kind", "in": "query", "schema": {"enum": ["cli_package", "other"]}}],
              "requestBody": {"content": {"multipart/form-data": {"schema": schema}}}}
    contract = {"paths": {"/eval/api/versions/{version_id}/artifacts": {"post": upload}},
                "components": {"schemas": {"Upload": {"properties": {"artifact_kind": {"type": "string"}}}}}}

    def post(path, query, request):
        if path == "/openapi.json":
            return 200, contract
        assert query == {"kind": ["cli_package"]} and path == "/api/versions/1/artifacts"
        raw = b"".join(request.data)
        assert int(request.get_header("Content-length")) == len(raw)
        assert b'name="artifact_kind"\r\n\r\ncli_package\r\n' in raw
        assert raw.count(b'name="file"') == 1 and file.read_bytes() in raw
        return 200, {}

    monkeypatch.setattr(platform, "respond", post)
    client = platform.client
    client.upload_binary("1", file, contract=client.artifact_contract())
    assert client.artifact_contract() == eval_delivery.ArtifactAPI("kind", "artifact_kind", documented=True)
    assert len(platform.calls) == 2
    upload["parameters"][0]["schema"]["enum"] = ["other"]
    schema["$ref"] = "https://other.invalid/Upload"
    assert eval_delivery.artifact_api(contract) == eval_delivery.ArtifactAPI(documented=True)
    upload["parameters"][0]["schema"] = {"anyOf": [{"type": "string"}, {"type": "null"}]}
    assert eval_delivery.artifact_api(contract).query == "kind"


def test_slot_must_be_explicit_for_generic_parameter_names():
    query = {"name": "slot", "in": "query", "schema": {"type": "string"}}
    form = {"type": {"type": "string"}, "artifact_type": {"type": "string"}}
    body = {"content": {"multipart/form-data": {"schema": {"properties": form}}}}
    route = {"parameters": [{"$ref": "#/components/parameters/Slot"}],
             "post": {"requestBody": {"$ref": "#/components/requestBodies/Upload"}}}
    schema = {"paths": {"/api/versions/{ref}/artifacts": route},
              "components": {"parameters": {"Slot": query}, "requestBodies": {"Upload": body}}}
    assert eval_delivery.artifact_api(schema) == eval_delivery.ArtifactAPI(documented=True)
    query["schema"]["enum"] = ["other", "cli_package"]
    form["artifact_type"]["const"] = "cli_package"
    assert eval_delivery.artifact_api(schema) == eval_delivery.ArtifactAPI("slot", "artifact_type", documented=True)


@pytest.mark.parametrize("style", ["form", "path", "literal"])
def test_documented_cli_upload_and_listing_before_one_run(tmp_path, platform, packages, monkeypatch, style):
    """Exercise the full queue, with no selector on the general version upload operation."""
    route = "/api/versions/{ref}/artifacts"
    field = "cli_package" if style == "form" else "file"
    multipart = {"properties": {field: {"type": "string", "format": "binary"}}, "required": [field]}
    post = {"requestBody": {"content": {"multipart/form-data": {"schema": multipart}}}}
    paths = {route: {"get": {"responses": {"200": {"content": {"application/json": {}}}}},
                     "post": {"description": "plain binary"}}}
    if style == "form":
        paths[route]["post"] = post
    else:
        paths[route + ("/{kind}" if style == "path" else "/cli_package")] = {"post": post}
    if style == "path":
        post["parameters"] = [{"in": "path", "name": "kind", "required": True, "schema": {"type": "string"}}]
        assert not eval_delivery.artifact_api({"paths": paths}).path_kind
        post["parameters"][0]["schema"]["enum"] = ["cli_package", "other"]

    respond = platform.respond
    target = "/api/versions/1/artifacts" + ("" if style == "form" else "/cli_package")
    uploads = []

    def service(path, query, request):
        if path == "/openapi.json":
            return 200, {"paths": paths}
        if path == "/api/versions/1/artifacts" and request.get_method() == "GET":
            return 200, {"artifacts": {"items": uploads}}
        if path.startswith("/api/versions/1/artifacts"):
            assert path == target and not query
            raw = b"".join(request.data)
            assert int(request.get_header("Content-length")) == len(raw)
            assert (f'name="{field}"; filename=').encode() in raw
            package, = packages[1]
            size = package.path.stat().st_size
            assert raw.count(package.path.read_bytes()) == 1
            uploads.append({"kind": "cli_package", "version_id": 1, "sha256": package.sha256, "bytes": size})
            platform.mock.versions[0].update(file_size=size, file_sha256=package.sha256)
            return 201, uploads[0]
        return respond(path, query, request)

    monkeypatch.setattr(platform, "respond", service)
    tasks = EvalTasks(tmp_path / "db", platform.client)
    job = tasks.submit(_submission())
    _settle(tasks)
    state = tasks.get(job)["rounds"][0]["delivery"]
    assert len(uploads) == len(platform.run_payloads) == 1
    assert state["slot"] == state["receipt_slot"] == "present" and state["cli_hash_matches"]
    assert state["inventory"]["current_cli"] == 1


def test_existing_job_migrates_events_and_rejects_stale_confirmation(tmp_path, platform, packages, monkeypatch):
    path = tmp_path / "db"
    tasks = EvalTasks(path, platform.client)
    job = tasks.submit(_submission())
    _settle(tasks)
    assert platform.mock.upload_posts == len(platform.run_payloads) == 1
    with sqlite3.connect(path) as db:
        db.execute("UPDATE rounds SET events=?", (json.dumps([{"detail": "version test has no cli_package artifact"}]),))
        for column in ("runner_fault", "progress_at", "delivery"):
            db.execute(f"ALTER TABLE rounds DROP COLUMN {column}")
    restarted = EvalTasks(path, platform.client)
    assert restarted.get(job)["runner_fault"] == restarted.history()[0]["runner_fault"] == "missing_cli_package"
    platform.now += 15
    _settle(restarted)
    row, = restarted.get(job)["rounds"]
    assert row["status"] == "done" and not row["abort_attempted"]
    assert row["runner_fault"] == "missing_cli_package" and row["delivery"]["source"] == "legacy"
    assert platform.mock.upload_posts == len(platform.run_payloads) == 1
    # Simulate a legacy client offering the identical package after a runner fault.
    monkeypatch.setattr(agent_package, "build", lambda directory: packages[1][0])
    restarted.submit(_submission())
    _settle(restarted)
    assert platform.mock.upload_posts == len(platform.run_payloads) == 2
    assert len(platform.mock.versions) == 1


def test_runner_requires_positive_evidence_of_local_selection():
    events = [{"message": "version example has no cli_package artifact"}, {"message": "agent start"}]
    assert eval_delivery.runner_fault(events) == "missing_cli_package"
    assert not eval_delivery.used_local_binary(events)
    assert not eval_delivery.runner_fault([{"message": "(no log)"}, {"text": "不回退本地 OPENCODE_BIN"}])
    events.append({"msg": "按版本下载 cli_package 失败（回退本地 OPENCODE_BIN）"})
    assert eval_delivery.used_local_binary(events)
    assert eval_delivery.runner_fault(list(reversed(events))) == "missing_cli_package"


def test_log_unwraps_server_envelope_and_keeps_non_enveloped_logs(platform, monkeypatch):
    requests = []

    def logs(path, query, request):
        requests.append((path, query))
        return 200, {"log": "第一行\n第二行", "label": "example"} if query else "program log"

    monkeypatch.setattr(platform, "respond", logs)
    assert platform.client.run_log(7).text == "第一行\n第二行"
    assert platform.client.run_log(7, download=True).text == "program log"
    assert requests == [("/api/runs/7/log", {"tail": ["100"]}), ("/api/runs/7/log", {})]


@pytest.mark.parametrize("status", [401, 408, 409, 422, 429])
def test_platform_upload_errors_are_visible_and_only_temporary_errors_retry(tmp_path, platform, packages,
                                                                          monkeypatch, status):
    tasks = eval_tasks.EvalTasks(tmp_path / "eval.sqlite3", platform.client)
    job = tasks.submit(_submission())
    respond = platform.respond

    def error(path, query, request):
        if path.endswith("/artifacts"):
            return status, {"detail": "上传请求未通过"}
        return respond(path, query, request)

    monkeypatch.setattr(platform, "respond", error)
    assert tasks.sync_once()
    round_, = tasks.get(job)["rounds"]
    assert f"HTTP {status}" in round_["error"] and "上传请求未通过" in round_["error"]
    assert round_["phase"] == ("upload" if status in {408, 409, 429} else "rejected")
    assert not tasks.sync_once()
    monkeypatch.setattr(platform, "respond", respond)
    platform.now += 30
    _settle(tasks)
    assert len(platform.run_payloads) == (status in {408, 409, 429})


def test_request_id_keeps_the_original_package_and_cleanup_keeps_pending_packages(tmp_path, platform, packages):
    source, builds = packages
    path = tmp_path / "eval.sqlite3"
    tasks = eval_tasks.EvalTasks(path, platform.client)
    request_id = "a" * 32
    assert tasks.submit(_submission(), request_id=request_id) == request_id
    first = tasks.get(request_id)["spec"]
    source.write_text("VALUE = 'second'\n", encoding="utf-8")
    restarted = eval_tasks.EvalTasks(path, platform.client)
    assert restarted.submit(_submission(), request_id=request_id) == request_id
    assert len(builds) == 1 and restarted.get(request_id)["spec"] == first
    for changed in (_submission(model="another"), _submission(repeats=[1])):
        with pytest.raises(EvalPlatformError) as exc:
            restarted.submit(changed, request_id=request_id)
        assert exc.value.status == 409
    second_job = restarted.submit(_submission())
    assert restarted.get(second_job)["spec"]["version"] != first["version"]
    first_package, second_package = builds
    assert first_package.path.is_file() and second_package.path.is_file()
    _settle(restarted)
    platform.now += 15
    _settle(restarted)
    source.write_text("VALUE = 'third'\n", encoding="utf-8")
    restarted.submit(_submission())
    assert not first_package.path.exists() and not second_package.path.exists() and builds[-1].path.is_file()


@pytest.mark.parametrize("extra", [{"agent_engine": "claude-code"}, {"version": None}, {"program": "unknown"},
                                   {"sha256": "foreign value"}])
def test_bad_ases_submission_is_rejected_before_build(tmp_path, platform, packages, extra):
    tasks = eval_tasks.EvalTasks(tmp_path / "eval.sqlite3", platform.client)
    with pytest.raises(EvalPlatformError):
        tasks.submit(_submission(**extra))
    assert not packages[1] and not tasks.history()


def test_missing_package_and_build_error_are_reported(tmp_path, platform, packages, monkeypatch):
    tasks = eval_tasks.EvalTasks(tmp_path / "eval.sqlite3", platform.client)
    job = tasks.submit(_submission())
    packages[1][0].path.unlink()
    assert tasks.sync_once()
    round_, = tasks.get(job)["rounds"]
    assert round_["phase"] == "rejected" and "找不到 ASES 打包文件" in round_["error"]
    assert not platform.calls

    def build_error(_directory):
        raise ValueError("找不到 ASES 的 Linux 运行环境。")

    monkeypatch.setattr(agent_package, "build", build_error)
    with pytest.raises(EvalPlatformError, match="找不到 ASES 的 Linux 运行环境") as exc:
        tasks.submit(_submission())
    assert exc.value.status == 422 and len(tasks.history()) == 1


def test_existing_database_job_can_be_retried_and_dispatched(tmp_path, packages):
    platform = PlatformStub(faults="")
    path = tmp_path / "eval.sqlite3"
    job = "b" * 32
    spec = {"eval_set": _SUITE, "version": "opencode-1.14.1", "agent_engine": "opencode",
            "model": "myai/deepseek-v3.2", "repeats": [1]}
    with sqlite3.connect(path) as db:
        db.executescript("""
            CREATE TABLE jobs (id TEXT PRIMARY KEY, endpoint TEXT NOT NULL, spec TEXT NOT NULL, created REAL NOT NULL);
            CREATE TABLE rounds (
                job TEXT NOT NULL, rep INTEGER NOT NULL, label TEXT NOT NULL, phase TEXT NOT NULL,
                due REAL, ticket TEXT, registration INTEGER, evaluation INTEGER, page INTEGER DEFAULT 1,
                status TEXT NOT NULL, detail TEXT DEFAULT '{}', attempts TEXT DEFAULT '[]',
                events TEXT DEFAULT '[]', error TEXT DEFAULT '', events_error TEXT DEFAULT '',
                synced REAL, finished REAL, PRIMARY KEY (job, rep)
            );
        """)
        db.execute("INSERT INTO jobs VALUES(?,?,?,?)", (job, platform.client.base_url, json.dumps(spec, sort_keys=True), 1))
        db.execute("INSERT INTO rounds(job,rep,label,phase,status,due) VALUES(?,1,'old-job','queued','queued',1)", (job,))
    tasks = eval_tasks.EvalTasks(path, platform.client)
    assert tasks.submit(spec, request_id=job) == job and tasks.get(job)["spec"] == spec
    assert tasks.sync_once()
    assert platform.run_payloads == [{**spec, "label": "old-job"}]
    assert not packages[1]
    new_job = tasks.submit(_submission())
    assert tasks.get(new_job)["rounds"][0]["phase"] == "upload"


def test_cli_package_is_offline_and_run_ases_prints_progress(tmp_path, platform, packages, monkeypatch, capsys):
    def unexpected(_address):
        pytest.fail("Packaging contacted the platform")

    monkeypatch.setattr(EvalPlatform, "from_env", unexpected)
    out = tmp_path / "output" / "ases-agent"
    assert cli.main(["eval", "package", "--out", str(out)]) == 0
    packaged = json.loads(capsys.readouterr().out)
    assert packaged == {"label": "ases-" + packaged["sha256"][:12], "sha256": sha256(out.read_bytes()).hexdigest()}

    monkeypatch.setattr(EvalPlatform, "from_env", lambda _address: platform.client)
    assert cli.main(["eval", "run-ases", "--suite", _SUITE, "--model", "myai/deepseek-v3.2", "--task", _TASK,
                     "--task", "pro-21-02", "--variant", "baseline", "--label", "对照", "--repeat", "3"]) == 0
    streams = capsys.readouterr()
    receipt = json.loads(streams.out)
    assert receipt["status"] == "queued" and receipt["label"] == "对照"
    version = packages[1][-1].label
    assert version != packaged["label"]
    assert sha256(platform.mock.uploads[1]).hexdigest() == packages[1][-1].sha256
    assert version not in streams.err + streams.out
    assert streams.err.splitlines() == [
        "正在打包 ASES…", "正在查找平台版本…", "正在登记版本…", "正在上传程序包…", "正在下发评测任务…",
    ]
    assert platform.run_payloads == [{"version": version, "agent_engine": "opencode", "eval_set": _SUITE,
                                      "model": "myai/deepseek-v3.2", "tasks": [_TASK, "pro-21-02"], "repeats": [3],
                                      "label": "对照", "start_judge": True, "variant": "baseline"}]


def test_cli_abilities_apply_to_package_and_run_ases(tmp_path, platform, packages, monkeypatch, capsys):
    output = tmp_path / "agent"
    assert cli.main(["eval", "package", "--out", str(output), "--abilities", "board,map"]) == 0
    label = json.loads(capsys.readouterr().out)["label"]
    with zipfile.ZipFile(output) as archive:
        assert json.loads(archive.read("ases/agent_config.json")) == {"abilities": ["map", "board"]}
    monkeypatch.setattr(EvalPlatform, "from_env", lambda _: platform.client)
    assert cli.main(["eval", "run-ases", "--suite", _SUITE, "--model", "myai/model", "--abilities", "map,board"]) == 0
    assert platform.run_payloads[0]["version"] == packages[1][-1].label != label
    assert platform.mock.version_abilities == {1: ("map", "board")}


def test_group_dispatches_in_round_order_and_reports_member_statistics(tmp_path, platform, packages):
    (packages[0].parent / "eval_agent.py").touch()
    platform.mock.versions.append({"id": 1, "label": "cc-fixture", "engine": "claude-code", "file_size": 1})
    data = {"program": "ases", "eval_set": "perf-acceptance", "model": "myai/fixture-model", "repeats": [1, 2],
            "arms": [{"abilities": list(abilities.ALL)}, {"abilities": []},
                     {"version": "cc-fixture", "agent_engine": "claude-code"}]}
    path = tmp_path / "eval.sqlite3"
    tasks = EvalTasks(path, platform.client)
    group = tasks.submit(data, request_id="a" * 32)
    first = tasks.get(group)
    assert first["title"] == "能力对比 · perf-acceptance · myai/fixture-model"
    assert first["kind"] == "ablation" and first["status"] == "uploading" and first["can_sync"]
    assert first["spec"] == {"program": "ases", "eval_set": "perf-acceptance", "model": "myai/fixture-model",
                             "repeats": [1, 2], "start_judge": True}
    tasks = EvalTasks(path, platform.client)
    assert tasks.submit(data, request_id=group) == group and len(packages[1]) == 2
    member_ids = [arm["id"] for arm in first["arms"]]
    for ident, enabled in zip(member_ids, (list(abilities.ALL), [], None), strict=True):
        job = tasks.get(ident)
        assert job["group"] == group and job["spec"]["abilities"] == enabled
    assert [job["id"] for job in tasks.history()] == [group]

    _settle(tasks)
    assert [(row["repeats"][0], row["label"].split("-")[-2]) for row in platform.run_payloads] == [
        (rep, ident) for rep in [1, 2] for ident in member_ids]
    assert [row["model"] for row in platform.run_payloads[:3]] == ["myai/fixture-model", "myai/fixture-model", "fixture-model"]
    assert platform.mock.upload_posts == 2
    platform.now += 15
    _settle(tasks, limit=120)
    group_result = tasks.get(group)
    reference, partial, external = group_result["arms"]
    assert group_result["status"] == "done" and group_result["finished_at"] and len(group_result["tasks"]) == 12
    assert reference["stats"] == {"runs": 24, "graded": 16, "passed": 8, "broken": 8, "pass_rate": .5,
                                   "tokens_per_run": 1804, "tool_calls_per_run": 8, "seconds_per_run": 56}
    assert partial["stats"]["pass_rate"] < reference["stats"]["pass_rate"]
    assert reference["versus"] is None and partial["versus"]["worse"] > 0 and external["versus"]["delta"] == 0
    assert all(arm["uses"]["traced"] == 24 for arm in group_result["arms"])
    assert reference["uses"]["abilities"]["experts"]["calls"] > 0
    assert partial["uses"]["abilities"]["experts"] == {"runs": 0, "calls": 0}
    assert all(len(row["cells"]) == 3 for row in group_result["tasks"])


@pytest.mark.parametrize("overrides", [
    {"arms": [{"abilities": []}]}, {"arms": [{"abilities": []}] * 13},
    {"arms": [{"abilities": ["map", "board"]}, {"abilities": ["board", "map"]}]},
    {"arms": [{"abilities": []}, {"abilities": ["recursive"]}]},
    {"arms": [{"abilities": []}, {"version": "x", "agent_engine": "y"}]},
    {"arms": [{"abilities": []}, {"version": "x"}]}, {"abilities": None}, {"version": "x"},
])
def test_group_submission_validates_all_arms_before_building(tmp_path, platform, packages, overrides):
    tasks = EvalTasks(tmp_path / "eval.sqlite3", platform.client)
    with pytest.raises(EvalPlatformError):
        tasks.submit(_submission(**{"arms": [{"abilities": ["map"]}, {"abilities": []}], **overrides}))
    assert tasks.history() == [] and not packages[1]


def test_a_failed_arm_build_creates_no_group_or_members(tmp_path, platform, packages, monkeypatch):
    build = agent_package.build

    def build_one(directory, *, abilities=None):
        if abilities == ():
            raise ValueError("无法打包该组。")
        return build(directory, abilities=abilities)

    monkeypatch.setattr(agent_package, "build", build_one)
    tasks = EvalTasks(tmp_path / "eval.sqlite3", platform.client)
    data = _submission(arms=[{"abilities": ["map"]}, {"abilities": []}])
    with pytest.raises(EvalPlatformError, match="无法打包"):
        tasks.submit(data)
    assert not tasks.history() and not list((tmp_path / "agent-packages").iterdir()) and not tasks.sync_once()


def test_stop_group_closes_undispatched_rounds_and_is_idempotent(tmp_path, platform, packages):
    tasks = EvalTasks(tmp_path / "eval.sqlite3", platform.client)
    group = tasks.submit(_submission(repeats=[1, 2], arms=[{"abilities": []}, {"abilities": ["map"]}]))
    assert tasks.sync_once()  # The first package has uploaded, but no dispatch has been claimed.
    assert tasks.stop(group) == tasks.stop(group) == "aborted"
    assert not tasks.sync_once() and platform.run_payloads == []
    assert all(round_["status"] == "aborted" for arm in tasks.get(group)["arms"] for round_ in arm["rounds"])


def test_stop_waits_for_concurrently_claimed_dispatch_to_be_confirmed(tmp_path, monkeypatch):
    p = PlatformStub(faults="")
    monkeypatch.setattr(eval_tasks, "time", lambda: p.now)
    path = tmp_path / "eval.sqlite3"
    tasks = EvalTasks(path, p.client)
    other = EvalTasks(path, p.client)
    job = tasks.submit({"eval_set": _SUITE, "model": "myai/model", "agent_engine": "opencode",
                        "version": "opencode-1.14.1", "tasks": [_TASK], "repeats": [1, 2]})
    respond = p.respond

    def stop_during_post(path, query, request):
        if path == "/api/runs" and request.get_method() == "POST":
            assert other.stop(job) == "confirming"
            assert other.get(job)["rounds"][1]["status"] == "aborted"
            assert not other.sync_once()
        return respond(path, query, request)

    monkeypatch.setattr(p, "respond", stop_during_post)
    assert tasks.sync_once() and tasks.get(job)["rounds"][0]["phase"] == "confirm"
    tasks = EvalTasks(path, p.client)
    _settle(tasks)
    assert tasks.stop(job) == "aborted" and not tasks.sync_once()
    assert len(p.run_payloads) == 1 and sum(method == "PATCH" for method, _, _ in p.calls) == 1


def test_refused_abort_remains_in_round_error_while_polling_continues(tmp_path, platform, packages, monkeypatch):
    tasks = EvalTasks(tmp_path / "eval.sqlite3", platform.client)
    job = tasks.submit(_submission())
    _settle(tasks)
    monkeypatch.setattr(platform.mock, "_patch", lambda *_: (409, {"detail": "已经停止"}))
    tasks.stop(job)
    _settle(tasks)
    error = tasks.get(job)["rounds"][0]["error"]
    assert "平台没有接受停止请求" in error and tasks.get(job)["finished_at"] is None
    platform.now += 15
    _settle(tasks)
    snapshot = tasks.get(job)
    assert snapshot["status"] == "done" and snapshot["rounds"][0]["error"] == error
    assert tasks.stop(job) == "done" and not tasks.sync_once()


@pytest.mark.parametrize("never_ready", [False, True])
def test_trace_retries_are_durable_low_priority_and_stop_after_five_reads(tmp_path, platform, packages, monkeypatch, never_ready):
    platform.mock.faults.add("late-logs")
    if never_ready:
        observe = platform.mock._observe

        def late(run, attempt, kind, name, query):
            if kind == "artifacts" and name is not None:
                platform.mock.log_reads[attempt["id"]] = platform.mock.log_reads.get(attempt["id"], 0) + 1
                return 404, {"detail": "答题日志尚未生成"}
            return observe(run, attempt, kind, name, query)

        monkeypatch.setattr(platform.mock, "_observe", late)
    path = tmp_path / "eval.sqlite3"
    tasks = EvalTasks(path, platform.client)
    job = tasks.submit(_submission(abilities=[]))
    _settle(tasks)
    platform.now += 15
    _settle(tasks)
    round_, = tasks.get(job)["rounds"]
    aid = round_["attempts"][0]["id"]
    assert round_["status"] == "done" and platform.mock.log_reads == {aid: 1}
    tasks = EvalTasks(path, platform.client)
    for expected, delay in enumerate((60, 120, 240, 480) if never_ready else (60, 120), 2):
        platform.now += delay - 1
        assert not tasks.sync_once()
        platform.now += 1
        if expected == 2:
            another = tasks.submit(_submission(abilities=["map"]))
            assert tasks.sync_once() and tasks.get(another)["rounds"][0]["phase"] == "queued"
            assert platform.mock.log_reads[aid] == 1
            tasks.stop(another)
        assert tasks.sync_once() and platform.mock.log_reads[aid] == expected
        assert not tasks.sync_once()
        tasks = EvalTasks(path, platform.client)
    with sqlite3.connect(path) as db:
        summary, due, failures = db.execute("SELECT summary,due,failures FROM traces WHERE job=?", (job,)).fetchone()
    assert due is None
    if never_ready:
        assert summary is None and failures == 5
    else:
        assert failures == 2 and json.loads(summary)["tools"]["Bash"] == 1
        assert "AssertionError" not in summary and "engine.py" not in summary
    platform.now += 1000
    assert not tasks.sync_once()


@pytest.mark.parametrize("page", ["", "/", "/eval", "/eval/", "/eval/docs", "/eval/redoc#section/intro", "/eval/runs/12?tab=log",
                                  "/eval/api"])
def test_any_platform_page_address_works(page):
    assert platform_url("https://platform.example.invalid" + page) == "https://platform.example.invalid/eval"


def test_interrupted_upload_continues_as_soon_as_the_portal_restarts(tmp_path):
    tasks = EvalTasks(tmp_path / "tasks.sqlite3", None)
    with tasks._db() as db:
        db.execute("INSERT INTO jobs(id,endpoint,spec,created) VALUES('j','e','{}',0)")
        db.execute("INSERT INTO rounds(job,rep,label,phase,status,due,ticket) VALUES('j',1,'l','upload','uploading',?,'t')",
                   (time.time() + 900,))
    tasks.start()
    tasks.close()
    with tasks._db() as db:
        row = db.execute("SELECT due, ticket FROM rounds").fetchone()
    assert row["due"] <= time.time() and row["ticket"] is None


def test_existing_program_excludes_registered_packages_from_defaults_and_submissions(tmp_path, platform):
    from ases.eval_catalog import catalog_defaults

    label = agent_package.AgentPackage(tmp_path / "package", "abcdef" * 10).label
    package = {"label": label, "id": 20, "engine": "opencode"}
    existing = {"label": "stock", "id": 10, "engine": "opencode"}
    for history in ([], [{"version_id": 20}], [{"version_label": label}]):
        assert catalog_defaults([package, existing], history, [])["default_versions"] == {"opencode": "stock"}
        assert catalog_defaults([package], history, [])["default_versions"] == {}
    external = {"version": label, "agent_engine": "opencode"}
    with pytest.raises(EvalPlatformError, match="ASES"):
        eval_tasks._submission({k: v for k, v in _submission(**external).items() if k != "program"}, platform.client)
    with pytest.raises(EvalPlatformError, match="ASES"):
        eval_tasks._submission(_submission(arms=[{"abilities": []}, external]), platform.client)


@pytest.mark.parametrize("variant", ["new", "baseline"])
def test_comparison_assigns_platform_variant_per_program(platform, variant):
    data = _submission(variant=variant, arms=[{"abilities": []}, {"version": "stock", "agent_engine": "opencode"}])
    members, _ = eval_tasks._submission(data, platform.client)
    assert [spec["variant"] for spec, _ in members] == ["new", "baseline"]


@pytest.mark.parametrize("kind", ["binary", "cli_package", "duplicate", "unavailable"])
def test_file_only_spec_requests_cli_and_reads_undocumented_inventory(
        tmp_path, platform, packages, monkeypatch, kind):
    """A file receipt and matching version digest alone must never authorize a run."""
    tasks = EvalTasks(tmp_path / "db", platform.client)
    job = tasks.submit(_submission())
    package, = packages[1]
    respond = platform.respond
    spec = {"properties": {"file": {"type": "string", "format": "binary"}}, "required": ["file"]}
    upload = {"requestBody": {"content": {"multipart/form-data": {"schema": spec}}}}

    def service(path, query, request):
        if path == "/openapi.json":
            return 200, {"paths": {"/api/versions/{ref}/artifacts": {"post": upload}}}
        if path == "/api/versions/1/artifacts":
            if request.get_method() == "POST":
                body = b"".join(request.data)
                assert b'name="kind"\r\n\r\ncli_package\r\n' in body and b'name="file"' in body
                assert len(body) == int(request.get_header("Content-length"))
                assert body.count(package.path.read_bytes()) == 1
                platform.mock.versions[0].update(file_sha256=package.sha256, file_size=package.path.stat().st_size)
                return 201, {"sha256": package.sha256}
            if kind == "unavailable":
                return 404, {}
            item = {"kind": "binary" if kind == "binary" else "cli_package", "sha256": package.sha256}
            return 200, {"items": [item, item] if kind == "duplicate" else [item]}
        return respond(path, query, request)

    monkeypatch.setattr(platform, "respond", service)
    _settle(tasks)
    row, = tasks.get(job)["rounds"]
    assert row["delivery"]["implicit_kind"]
    assert len(platform.run_payloads) == int(kind == "cli_package")
    if kind != "cli_package":
        assert row["phase"] == "rejected" and row["delivery"]["blocked"]
        assert "cli_package" in row["error"]


def _json_upload():
    props = {k: {"type": "string"} for k in ("kind", "content", "filename", "encoding", "mime")}
    return {"requestBody": {"content": {"application/json": {"schema": {"properties": props}}}}}


def test_explicit_binary_only_contract_never_posts_an_ases_file(tmp_path, platform, packages, monkeypatch):
    tasks = EvalTasks(tmp_path / "db", platform.client)
    job = tasks.submit(_submission())
    post = _json_upload()
    props = post["requestBody"]["content"]["application/json"]["schema"]["properties"]
    props["kind"]["enum"] = ["binary"]
    api = eval_delivery.artifact_api({"paths": {"/api/versions/{id}/artifacts": {"post": post}}})
    monkeypatch.setattr(platform.client, "artifact_contract", lambda: api)
    _settle(tasks)
    row, = tasks.get(job)["rounds"]
    assert row["phase"] == "rejected" and row["delivery"]["blocked"] and "cli_package" in row["error"]
    assert not platform.mock.upload_posts and not platform.run_payloads


@pytest.mark.parametrize("outcome", ["ok", "wrong_kind", "corrupt", "short", "oversize", "unavailable"])
def test_typed_json_repair_and_download_before_dispatch(tmp_path, platform, packages, monkeypatch, outcome):
    from base64 import b64decode

    tasks = EvalTasks(tmp_path / "db", platform.client)
    job = tasks.submit(_submission())
    package, = packages[1]
    payload = package.path.read_bytes()
    platform.mock.versions.append({"id": 428, "label": package.label, "engine": "opencode",
                                   "file_size": len(payload), "file_sha256": package.sha256})
    items = [{"kind": "binary", "sha256": package.sha256, "id": 1}]
    respond = platform.respond
    writes = []

    def service(path, query, request):
        if path == "/openapi.json":
            return 200, {"paths": {"/api/v1/versions/{id}/artifacts": {"get": {}, "post": _json_upload()}}}
        if path == "/api/v1/versions/428/artifacts":
            if request.get_method() == "GET":
                return 200, {"version_id": 428, "items": items}
            raw = b"".join(request.data)
            assert request.get_header("Content-type") == "application/json"
            assert len(raw) == int(request.get_header("Content-length"))
            data = json.loads(raw)
            assert b64decode(data.pop("content"), validate=True) == payload
            assert data == {"kind": "cli_package", "filename": package.path.name,
                            "encoding": "base64", "mime": "application/octet-stream"}
            writes.append(path)
            items.append({"kind": "cli_package", "artifact_id": 52, "sha256": package.sha256,
                          "download": "https://other.invalid/private"})
            return 201, {"kind": "binary"} if outcome == "wrong_kind" else items[-1]
        if path == "/api/v1/artifacts/52/download":
            assert request.get_method() == "GET" and urlsplit(request.full_url).hostname == "first.example.invalid"
            if outcome == "unavailable":
                return 404, {}
            return 200, {"corrupt": b"!" + payload[1:], "short": payload[:-1],
                         "oversize": payload + b"!"}.get(outcome, payload)
        return respond(path, query, request)

    monkeypatch.setattr(platform, "respond", service)
    _settle(tasks)
    row, = tasks.get(job)["rounds"]
    assert len(writes) == 1 and len(platform.run_payloads) == int(outcome == "ok")
    assert "private" not in json.dumps(row["delivery"])
    if outcome == "ok":
        assert row["delivery"]["download_matches"]
        assert eval_program.ensure_version(platform.client, package, confirmed_ref="") == "428"
        assert len(writes) == 1 and platform.calls[-1][1] == "/api/v1/artifacts/52/download"
    else:
        assert row["phase"] == "rejected" and row["delivery"]["blocked"]
        assert "cli_package" in row["error"]


def test_attempt_route_never_authorizes_upload_and_streamed_base64_is_exact(tmp_path, platform, monkeypatch):
    from base64 import b64decode

    schema = {"paths": {"/api/v1/attempts/{id}/artifacts": {"post": _json_upload()}}}
    assert not eval_delivery.artifact_api(schema).json_base64
    schema["paths"]["/api/versions/{ref}/artifacts"] = {"post": _json_upload()}
    contract = eval_delivery.artifact_api(schema)
    file = tmp_path / "测试"
    payload = bytes(range(256)) * 4096 + b"x"
    file.write_bytes(payload)

    def service(path, query, request):
        assert path == "/api/versions/7/artifacts"
        blocks = list(request.data)
        assert len(blocks) >= 4
        body = b"".join(blocks)
        assert len(body) == int(request.get_header("Content-length"))
        assert b64decode(json.loads(body)["content"], validate=True) == payload
        return 201, {}

    monkeypatch.setattr(platform, "respond", service)
    platform.client.upload_binary("7", file, contract=contract)


class SplitVersionService:
    """The public inventory is always binary, independent of execution-side availability."""

    def __init__(self, platform, monkeypatch):
        self.respond = platform.respond
        self.mock = platform.mock
        self.synced = False
        self.first = "failed: 404 version not found at private-service"
        self.second = True
        self.rejection = "该版本在执行侧无 cli_package artifact，无法提交"
        self.posts = []
        self.lose_receipt = False
        self.reject_again = False
        self.mismatch = False
        monkeypatch.setattr(platform, "respond", self.request)

    def request(self, path, query, request):
        if path == "/openapi.json":
            fields = {"file": {"type": "string", "format": "binary"}}
            post = {"requestBody": {"content": {"multipart/form-data": {"schema": {"properties": fields}}}}}
            get = {"responses": {"200": {"content": {"application/json": {}}}}}
            return 200, {"paths": {"/api/versions/{ref}/artifacts": {"post": post, "get": get}}}
        if path == "/api/versions/1/artifacts":
            version = self.mock.versions[0]
            if request.get_method() == "GET":
                item = {"kind": "binary", "sha256": version["file_sha256"], "size": version["file_size"]}
                if self.mismatch:
                    item["sha256"] = "0" * 64
                return 200, {"version_id": 1, "label": version["label"], "items": [item]}
            status, receipt = self.respond(path, query, request)
            version.pop("has_cli_package", None)
            sync = self.first if self.mock.upload_posts == 1 else self.second
            self.synced = sync is True
            if sync is not None:
                receipt["theseus_sync"] = sync
            return status, receipt
        if path == "/api/runs" and request.get_method() == "POST":
            self.posts.append(json.loads(request.data))
            if self.rejection and (self.reject_again or not self.synced):
                return 422, {"detail": self.rejection}
            response = self.respond(path, query, request)
            if self.lose_receipt:
                raise TimeoutError
            return response
        return self.respond(path, query, request)


def test_runner_sync_uses_original_request_once_after_explicit_rejection(tmp_path, platform, packages, monkeypatch):
    service = SplitVersionService(platform, monkeypatch)
    tasks = EvalTasks(tmp_path / "db", platform.client)
    job = tasks.submit(_submission(label="paired", variant="new", repeats=[1, 2], start_judge=True))
    assert tasks.sync_once() and tasks.sync_once()
    row = tasks.get(job)["rounds"][0]
    assert row["phase"] == "upload" and row["delivery"]["sync_retry"]
    assert "private-service" not in json.dumps(row)
    tasks = EvalTasks(tmp_path / "db", platform.client)
    _settle(tasks)
    row, other = tasks.get(job)["rounds"]
    assert service.posts[0] == service.posts[1] == platform.run_payloads[0]
    assert service.posts[0]["tasks"] == [_TASK] and service.posts[0]["repeats"] == [1]
    assert row["delivery"]["theseus_sync"] is True and row["delivery"]["sync_retry"]
    assert row["delivery"]["inventory"]["current_cli"] == 0 and not row["delivery"]["cli_hash_matches"]
    assert other["delivery"]["source"] == "reuse"
    assert platform.mock.upload_posts == 2 and len(platform.run_payloads) == 2
    assert len(packages[1]) == 1
    assert {post["version"] for post in service.posts} == {packages[1][0].label}
    assert sha256(platform.mock.uploads[1]).hexdigest() == packages[1][0].sha256


@pytest.mark.parametrize("failure", [False, "true", 1, "failed: 507 storage full", "failed: 403", "failed: timeout", None])
def test_unknown_or_failed_sync_is_not_runner_evidence(tmp_path, platform, packages, monkeypatch, failure):
    service = SplitVersionService(platform, monkeypatch)
    service.first = failure
    tasks = EvalTasks(tmp_path / "db", platform.client)
    job = tasks.submit(_submission())
    _settle(tasks)
    assert tasks.get(job)["rounds"][0]["delivery"]["blocked"]
    assert not service.posts and platform.mock.upload_posts == 1


@pytest.mark.parametrize("fault", ["wrong_hash", "another_422", "model_422", "failed_again", "guard_again", "lost", "accepted",
                                   "version_changed", "no_confirmation"])
def test_only_one_safe_registration_and_repair(tmp_path, platform, packages, monkeypatch, fault):
    service = SplitVersionService(platform, monkeypatch)
    if fault == "wrong_hash":
        service.first = True
        service.mismatch = True
    if fault == "another_422":
        service.rejection = "任务选项有误，cli_package 格式不兼容"
    if fault == "model_422":
        service.rejection = "invalid model missing_cli_package"
    if fault == "failed_again":
        service.second = service.first
    if fault == "no_confirmation":
        service.second = None
    if fault == "guard_again":
        service.reject_again = True
    if fault in ("accepted", "lost"):
        service.rejection = ""
        service.lose_receipt = fault == "lost"
    tasks = EvalTasks(tmp_path / "db", platform.client)
    job = tasks.submit(_submission())
    if fault == "version_changed":
        assert tasks.sync_once() and tasks.sync_once()
        platform.mock.versions[0]["id"] = 99
    _settle(tasks)
    platform.now += 35
    _settle(tasks)
    row, = tasks.get(job)["rounds"]
    assert len(service.posts) == (0 if fault == "wrong_hash" else 2 if fault == "guard_again" else 1)
    assert platform.mock.upload_posts == (2 if fault in ("failed_again", "guard_again", "no_confirmation") else 1)
    if fault in ("lost", "accepted"):
        assert len(platform.run_payloads) == 1
    else:
        assert not platform.run_payloads and row["phase"] == "rejected"


def test_run_ases_cli_repairs_execution_version(tmp_path, platform, packages, monkeypatch, capsys):
    service = SplitVersionService(platform, monkeypatch)
    monkeypatch.setattr(EvalPlatform, "from_env", lambda _address: platform.client)
    assert cli.main(["eval", "run-ases", "--suite", _SUITE, "--model", "myai/demo", "--task", _TASK]) == 0
    assert len(platform.run_payloads) == 1 and service.posts == platform.run_payloads * 2
    assert platform.mock.upload_posts == 2 and "private-service" not in capsys.readouterr().err


@pytest.mark.parametrize("mode", ["cli", "portal", "rejection", "unreachable"])
def test_controller_handles_single_program_without_guard_post(tmp_path, platform, packages, monkeypatch, capsys, mode):
    from ases import eval_controller

    service = SplitVersionService(platform, monkeypatch)
    monkeypatch.setenv("ASES_EVAL_REPAIR_URL", platform.client.base_url)
    monkeypatch.setenv("ASES_EVAL_REPAIR_SSH", "controller")
    checked = []

    def verify(endpoint, manifest):
        pkg, = packages[1]
        assert not service.posts and endpoint == platform.client.base_url
        assert manifest == [(1, pkg.path.stat().st_size, pkg.sha256)]
        checked.append(manifest)
        if mode == "unreachable":
            raise EvalPlatformError("SSH 配置不可用", status=422)
        service.synced = mode != "rejection"
        return ["repaired"]

    monkeypatch.setattr(eval_controller, "verify", verify)
    if mode == "cli":
        monkeypatch.setattr(EvalPlatform, "from_env", lambda _address: platform.client)
        assert cli.main(["eval", "run-ases", "--suite", _SUITE, "--model", "myai/demo", "--task", _TASK]) == 0
        assert "控制机已下载核验" in capsys.readouterr().err
    else:
        tasks = EvalTasks(tmp_path / "db", platform.client)
        job = tasks.submit(_submission())
        _settle(tasks)
        row, = tasks.get(job)["rounds"]
        assert row["delivery"]["controller_status"] == ("failed" if mode == "unreachable" else "repaired")
        if mode in ("rejection", "unreachable"):
            assert row["phase"] == "rejected" and row["delivery"]["blocked"]
    assert platform.mock.upload_posts == len(checked) == 1
    assert len(service.posts) == int(mode != "unreachable")
    assert len(platform.run_payloads) == int(mode in ("cli", "portal"))
