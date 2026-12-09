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
                    "/eval/api/runs": [_RUN],
                    "/eval/api/runs/91": _RUN,
                    "/eval/api/runs/91/attempts": [{"short_id": "case-01", "status": "done", "resolved": True}],
                }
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
