import json
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler
from urllib.parse import parse_qs, urlsplit

import pytest

from ases import cli
from ases.eval_platform import EvalPlatform, EvalPlatformError

from test_portal_live import serve_portal

_SUITE = {"slug": "fixture-suite", "name": "Fixture suite", "task_count": 2}
_VERSION = {"label": "fixture-version", "engine": "opencode", "file_size": 10, "file_path": "/fixture/private"}
_RUN = {"id": 12, "evaluation_id": 91, "label": "fixture-run", "status": "queued"}
_CREDENTIAL = "fixture-platform-token"


@pytest.fixture
def eval_endpoint(loopback_http):
    @contextmanager
    def start():
        calls = []
        tracked = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def respond(self, status, data, headers=()):
                body = json.dumps(data).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                for name, value in headers:
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                url = urlsplit(self.path)
                calls.append(("GET", url.path, parse_qs(url.query), dict(self.headers)))
                data = {
                    "/eval/api/eval-sets": [_SUITE],
                    "/eval/api/eval-sets/fixture-suite/tasks": [{"short_id": "case-01"}, {"short_id": "case-02"}],
                    "/eval/api/versions": [_VERSION],
                    "/eval/api/runs": [*tracked, _RUN],
                    "/eval/api/runs/91": _RUN,
                    "/eval/api/runs/91/attempts": [{"short_id": "case-01", "status": "done", "resolved": True}],
                }
                for row in tracked:
                    prefix = "/eval/api/runs/" + str(row["evaluation_id"])
                    data.update({prefix: {**row, "task_count": 1, "tokens_total": 108, "status": "done"},
                                 prefix + "/attempts": [{"short_id": "case-02", "resolved": False}],
                                 prefix + "/events": [{"message": "judge finished"}]})
                if url.path.endswith("/api/eval-sets/redirect/tasks"):
                    self.respond(302, {}, [("Location", "/eval/api/should-not-follow")])
                elif url.path.endswith("/api/eval-sets/forbidden/tasks"):
                    self.respond(403, {"detail": _CREDENTIAL})
                else:
                    self.respond(200, data[url.path])

            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                if self.headers["Content-Type"] == "application/json":
                    body = json.loads(body)
                calls.append(("POST", self.path, body, dict(self.headers)))
                if self.path == "/eval/api/runs" and body["model"] == "missing":
                    self.respond(422, {"detail": [{"loc": ["body", "model"], "msg": "unknown model"}]})
                elif self.path == "/eval/api/runs" and body["model"] == "tracked":
                    rep = body["repeats"][0]
                    record = {"id": rep, "evaluation_id": 700 + rep, "label": body["label"], "status": "queued"}
                    tracked.append(record)
                    self.respond(200, {k: record[k] for k in ("id", "label", "status")})
                elif self.path == "/eval/api/runs":
                    self.respond(200, {**_RUN, "started": "fixture shell banner"})
                elif self.path == "/eval/api/versions":
                    self.respond(201, _VERSION)
                elif self.path == "/eval/api/versions/fixture-version/artifacts":
                    self.respond(201, {"file_size": len(body)})

        with loopback_http(Handler) as port:
            yield f"http://127.0.0.1:{port}/eval/docs", calls

    return start


def test_platform_portal_catalog_submit_and_attempts(eval_endpoint, serve_portal):
    with eval_endpoint() as (url, calls), serve_portal(eval_platform=EvalPlatform(url, token=_CREDENTIAL)) as request:
        assert not calls
        code, catalog = request("GET", "/api/eval/catalog")
        assert code == 200 and catalog["suites"] == [_SUITE]
        assert catalog["versions"] == [{k: v for k, v in _VERSION.items() if k != "file_path"}]
        code, tasks = request("GET", "/api/eval/tasks?suite=fixture-suite")
        assert code == 200 and tasks == {"short_ids": ["case-01", "case-02"]}
        data = {"eval_set": _SUITE["slug"], "version": _VERSION["label"], "agent_engine": "opencode",
                "model": "fixture-model", "tasks": ["case-02"], "variant": "baseline", "repeats": [1, 3],
                "start_judge": True}
        assert request("POST", "/api/eval/runs", data)[0] == 403
        assert request("POST", "/api/eval/runs", {**data, "agent_engine": "pi"}, authorized=True)[0] == 400
        assert all(method == "GET" for method, *_ in calls)
        assert request("POST", "/api/eval/runs", data, authorized=True) == (202, _RUN)
        assert calls[-1][:3] == ("POST", "/eval/api/runs", data)
        assert request("GET", "/api/eval/runs?suite=fixture-suite&page=2") == (200, {"runs": [_RUN]})
        assert calls[-1][2] == {"eval_set": ["fixture-suite"], "limit": ["50"], "page": ["2"]}
        assert request("GET", "/api/eval/runs/91") == (200, {"run": _RUN})
        status, body = request("GET", "/api/eval/runs/91/attempts")
        assert status == 200 and body["attempts"][0]["resolved"]
        assert all(headers["Authorization"] == f"Bearer {_CREDENTIAL}" for *_, headers in calls)
        status, body = request("POST", "/api/eval/runs", {**data, "model": "missing"}, authorized=True)
        assert status == 422 and "body.model unknown model" in body["error"]


def test_disabled_platform_does_not_affect_portal(serve_portal):
    with serve_portal() as request:
        assert request("GET", "/api/jobs")[0] == 200
        status, body = request("GET", "/api/eval/catalog")
        assert status == 503 and "ASES_EVAL_BASE_URL" in body["error"]


def test_client_does_not_follow_platform_redirects_or_expose_credentials(eval_endpoint):
    with eval_endpoint() as (url, calls):
        client = EvalPlatform(url, token=_CREDENTIAL)
        with pytest.raises(EvalPlatformError, match="HTTP 302"):
            client.tasks("redirect")
        assert len(calls) == 1
        with pytest.raises(EvalPlatformError, match="鉴权配置") as error:
            client.tasks("forbidden")
        assert _CREDENTIAL not in str(error.value)
        with pytest.raises(EvalPlatformError, match="单个标识符"):
            client.tasks("../../versions")
        assert len(calls) == 2


def test_cli_register_upload_and_submit_does_not_guess_a_local_engine(eval_endpoint, tmp_path, monkeypatch, capsys):
    binary = tmp_path / "opencode-fixture"
    binary.write_bytes(b"fixture program")
    with eval_endpoint() as (url, calls):
        monkeypatch.setenv("ASES_EVAL_BASE_URL", url)
        monkeypatch.delenv("ASES_EVAL_TOKEN", raising=False)
        monkeypatch.delenv("ASES_EVAL_COOKIE", raising=False)
        assert cli.main(["eval", "register-version", _VERSION["label"], "--engine", "opencode"]) == 0
        assert calls[-1][:3] == ("POST", "/eval/api/versions", {"label": _VERSION["label"], "engine": "opencode"})
        assert cli.main(["eval", "upload-binary", _VERSION["label"], str(binary), "--confirm-upload"]) == 0
        assert calls[-1][2] == b"fixture program"
        assert calls[-1][3]["Content-Type"] == "application/octet-stream"
        capsys.readouterr()
        assert cli.main(["eval", "submit", "--suite", _SUITE["slug"], "--version", _VERSION["label"],
                         "--engine", "opencode", "--model", "fixture-model"]) == 0
        assert "tasks" not in calls[-1][2] and calls[-1][2]["repeats"] == [1]
        receipt = json.loads(capsys.readouterr().out)
        assert receipt == _RUN


def test_batch_dispatch_collects_results_without_browser_and_keeps_them_after_restart(serve_portal, eval_endpoint):
    import time

    with eval_endpoint() as (url, calls), serve_portal(eval_platform=EvalPlatform(url)) as request:
        payload = {"suite": "fixture-suite", "source": "eval-platform", "agent_engine": "opencode",
                   "version": "fixture-version", "model": "tracked", "repeats": [1, 3], "tasks": ["case-02"],
                   "request_id": "a" * 32}
        assert request("POST", "/api/batches", payload)[0] == 403
        code, created = request("POST", "/api/batches", payload, authorized=True)
        assert code == 202 and created["id"] == payload["request_id"]
        assert request("POST", "/api/batches", payload, authorized=True) == (202, created)
        assert request("POST", "/api/batches", {**payload, "model": "changed"}, authorized=True)[0] == 409
        # No HTTP read drives the worker. Wait for it to collect both result sets.
        deadline = time.monotonic() + 6
        while sum(path.endswith("/attempts") for _, path, *_ in calls) < 2:
            assert time.monotonic() < deadline
            time.sleep(.02)
        posts = [body for method, _, body, _ in calls if method == "POST"]
        assert [p["repeats"] for p in posts] == [[1], [3]]
        assert len({p["label"] for p in posts}) == 2
        assert all(p["tasks"] == ["case-02"] and p["eval_set"] == "fixture-suite" for p in posts)

    with serve_portal() as request:
        job_id = created["id"]
        for path, key in (("/api/jobs", "jobs"), ("/api/batches", "batches")):
            history = request("GET", path)[1][key]
            assert [(j["id"], j["kind"], j["status"]) for j in history] == [(job_id, "eval", "done")]
        status, job = request("GET", f"/api/jobs/{job_id}/report")
        assert status == 200 and job["finished_at"] and not job["can_sync"]
        assert request("GET", f"/api/batches/{job_id}") == (200, job)
        assert [r["evaluation_id"] for r in job["rounds"]] == [701, 703]
        for row in job["rounds"]:
            assert row["attempts"][0]["resolved"] is False and row["run"]["tokens_total"] == 108
            assert row["events"][0]["message"] == "judge finished" and row["synced_at"]


def test_uncertain_dispatch_is_reconciled_after_restart_and_late_results_are_collected(tmp_path, monkeypatch):
    from ases import eval_tasks

    clock = [1000]
    monkeypatch.setattr(eval_tasks, "time", lambda: clock[0])

    class Platform:
        base_url = "https://fixture.invalid/eval"
        submission = staticmethod(EvalPlatform.submission)
        sent = []
        pages = []
        tries = 0

        def submit(self, data):
            self.sent.append(data)
            raise EvalPlatformError("派发回执丢失", status=502)

        def runs(self, *, suite, page):
            self.pages.append(page)
            if page == 1:
                return [{"id": 50, "evaluation_id": 90, "label": "another-job"}] * 50
            return [{"id": 5, "evaluation_id": 9, "label": self.sent[0]["label"]}]

        def run(self, eid):
            assert eid == 9
            return {"status": "done", "task_count": 1}

        def attempts(self, eid):
            self.tries += 1
            return [] if self.tries == 1 else [{"short_id": "fixture", "resolved": True}]

        def events(self, eid):
            raise EvalPlatformError("事件暂不可用", status=503)

    path = tmp_path / "tasks.sqlite3"
    client = Platform()
    tasks = eval_tasks.EvalTasks(path, client)
    job = tasks.submit({"eval_set": "suite", "agent_engine": "opencode", "version": "v", "model": "m"})
    assert tasks.sync_once()
    assert "回执" in tasks.get(job)["rounds"][0]["error"]
    tasks = eval_tasks.EvalTasks(path, client)
    for _ in range(3):
        clock[0] += 60
        assert tasks.sync_once()
    assert len(client.sent) == 1 and client.pages == [1, 2]
    result = tasks.get(job)
    assert not result["finished_at"] and "等待逐题" in result["rounds"][0]["error"]
    clock[0] += 60
    assert tasks.sync_once()
    result = tasks.get(job)
    assert result["finished_at"] and result["status"] == "done"
    assert result["rounds"][0]["attempts"][0]["resolved"] and result["rounds"][0]["events_error"]
    assert not tasks.sync_once()


def test_dispatch_rejection_records_the_upstream_field_and_never_reposts(eval_endpoint, tmp_path):
    from ases.eval_tasks import EvalTasks

    with eval_endpoint() as (url, calls):
        tasks = EvalTasks(tmp_path / "eval.sqlite3", EvalPlatform(url))
        job = tasks.submit({"eval_set": "fixture-suite", "agent_engine": "opencode",
                            "version": "fixture-version", "model": "missing"})
        assert tasks.sync_once() and not tasks.sync_once()
        snapshot = tasks.get(job)
        assert snapshot["status"] == "failed" and snapshot["finished_at"]
        assert "body.model unknown model" in snapshot["rounds"][0]["error"]
        assert len(calls) == 1


def test_running_job_keeps_last_results_on_outage_and_only_resumes_on_original_platform(tmp_path, monkeypatch):
    from ases import eval_tasks

    clock = [1000]
    monkeypatch.setattr(eval_tasks, "time", lambda: clock[0])

    class Platform:
        base_url = "https://a.invalid/eval"
        submission = staticmethod(EvalPlatform.submission)
        status = "running"
        result_available = True

        def submit(self, data):
            return {"id": 12, "evaluation_id": 37, "status": "queued"}

        def run(self, eid):
            assert eid == 37
            return {"status": self.status, "task_count": 1}

        def attempts(self, eid):
            if not self.result_available:
                raise EvalPlatformError("attempts HTTP 502", status=502)
            return [{"short_id": "task", "resolved": self.status == "done"}]

        def events(self, eid):
            return [{"message": self.status}]

    path = tmp_path / "eval.sqlite3"
    client = Platform()
    tasks = eval_tasks.EvalTasks(path, client)
    job = tasks.submit({"eval_set": "suite", "agent_engine": "opencode", "version": "v", "model": "m"})
    assert tasks.sync_once() and tasks.sync_once()
    first = tasks.get(job)["rounds"][0]
    clock[0] += 60
    client.result_available, client.status = False, "judging"
    assert tasks.sync_once()
    row = tasks.get(job)["rounds"][0]
    assert row["attempts"] == first["attempts"] and row["synced_at"] == first["synced_at"]
    assert row["error"] == "attempts HTTP 502" and row["events"] == [{"message": "judging"}]
    clock[0] += 60
    other = Platform()
    other.base_url = "https://b.invalid/eval"
    switched = eval_tasks.EvalTasks(path, other)
    assert not switched.sync_once() and not switched.get(job)["can_sync"]
    client.result_available, client.status = True, "done"
    restarted = eval_tasks.EvalTasks(path, client)
    assert restarted.sync_once()
    result = restarted.get(job)
    assert result["finished_at"] and result["rounds"][0]["attempts"][0]["resolved"]
