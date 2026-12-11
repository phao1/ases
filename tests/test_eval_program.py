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

from ases import agent_package, cli, eval_tasks
from ases.eval_mock import MockEvalPlatform
from ases.eval_platform import EvalPlatform, EvalPlatformError, platform_url
from ases.eval_tasks import EvalTasks

_SUITE = "swe-bench-pro-v2-python"
_TASK = "pro-v2-py-01"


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
        response = BytesIO(json.dumps(body).encode())
        if status >= 400:
            raise HTTPError(request.full_url, status, "Fixture response", {}, response)
        response.status = status
        return response

    def respond(self, path: str, query: dict, request: Request) -> tuple[int, object]:
        if request.data is None:
            status, body = self.mock._get(path, query, empty=False)
            if path == "/api/versions" and not self.reports_hash:
                body = [{key: value for key, value in row.items() if key != "file_sha256"} for row in body]
            return status, body
        raw = request.data if isinstance(request.data, bytes) else b"".join(request.data)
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

    def small_build(directory):
        package = build(directory, runtime=runtime, runtime_sha256=sha256(program).hexdigest(), sources=sources)
        builds.append(package)
        return package

    monkeypatch.setattr(agent_package, "build", small_build)
    return source, builds


def _settle(tasks):
    for _ in range(30):
        if not tasks.sync_once():
            return
    pytest.fail("Unexpected repeated synchronization at the same time")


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
                              ("POST", "/api/versions/1/artifacts", 120)]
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


def test_older_platform_reuses_the_confirmed_upload_across_rounds_and_restarts(tmp_path, platform, packages, monkeypatch):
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
    restarted = eval_tasks.EvalTasks(path, platform.client)
    restarted.submit(_submission(label="第二次"))
    _settle(restarted)
    assert platform.mock.upload_posts == 1
    assert len(platform.mock.versions) == 1
    assert len(platform.run_payloads) == 3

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
        ("POST", "/api/versions/1/artifacts"),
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
    assert label in result["rounds"][0]["error"] and "校验值" in result["rounds"][0]["error"]
    assert platform.mock.upload_posts == (where == "receipt")
    assert not tasks.sync_once() and not platform.run_payloads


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
                     "--task", "pro-v2-py-02", "--variant", "baseline", "--label", "对照", "--repeat", "3"]) == 0
    streams = capsys.readouterr()
    receipt = json.loads(streams.out)
    assert receipt["status"] == "queued" and receipt["label"] == "对照"
    assert [line.split()[0] for line in streams.err.splitlines()] == [
        "正在打包", "正在查找平台版本", "正在登记版本", "正在上传", f"正在下发评测任务（{packaged['label']}）…",
    ]
    assert platform.run_payloads == [{"version": packaged["label"], "agent_engine": "opencode", "eval_set": _SUITE,
                                      "model": "myai/deepseek-v3.2", "tasks": [_TASK, "pro-v2-py-02"], "repeats": [3],
                                      "label": "对照", "start_judge": True, "variant": "baseline"}]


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
