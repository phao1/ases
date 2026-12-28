import http.client
import json
import os
import stat
import zipfile
from contextlib import contextmanager
from hashlib import sha256
from http.server import BaseHTTPRequestHandler
from io import BytesIO
from time import monotonic, sleep
from unittest.mock import MagicMock, Mock
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit

import pytest

from ases import abilities, cli, cli_compare, config, eval_platform, eval_settings, eval_tasks, portal
from ases.compare import CompareRuntime
from ases.eval_mock import MockEvalPlatform
from ases.eval_platform import EvalPlatform, EvalPlatformError

from test_portal_live import portal_config_root, serve_portal

_SUITE = "swe-bench-pro-21"
_VERSION = "opencode-1.14.1"
_TASK = "pro-21-02"
_CREDENTIAL = "fixture-eval-credential"


@pytest.fixture(autouse=True)
def no_eval_environment(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "RUNS_DIR", tmp_path)
    for name in ("ASES_EVAL_BASE_URL", "ASES_EVAL_TOKEN", "ASES_EVAL_COOKIE", "ASES_EVAL_CA_FILE",
                 "ASES_EVAL_MOCK_FAULTS"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def eval_endpoint(loopback_http):
    @contextmanager
    def start(**settings):
        mock = MockEvalPlatform(**settings)
        with loopback_http(mock.handler()) as port:
            yield f"http://127.0.0.1:{port}/eval", mock

    return start


@pytest.fixture
def refused_connection(monkeypatch, loopback_http):
    connect = http.client.HTTPConnection.connect

    def refuse_one_port(connection):
        if connection.host == "127.0.0.1" and connection.port == 1:
            raise ConnectionRefusedError
        return connect(connection)

    monkeypatch.setattr(http.client.HTTPConnection, "connect", refuse_one_port)
    return "http://127.0.0.1:1/eval"


def _spec(**overrides):
    return {"eval_set": _SUITE, "version": _VERSION, "agent_engine": "opencode",
            "model": "deepseek-v3.2", "tasks": [_TASK], **overrides}


def _portal_spec(**overrides):
    spec = _spec(**overrides)
    suite = spec.pop("eval_set")
    return {**spec, "suite": suite, "source": "eval-platform"}


def _settings(url, **overrides):
    return {"base_url": url, "auth": "none", **overrides}


def _wait_for(check):
    end = monotonic() + 6
    while monotonic() < end:
        if result := check():
            return result
        sleep(.01)
    pytest.fail("The worker did not reach the expected state")


def _mock_response(url, suffix):
    endpoint = urlsplit(url)
    connection = http.client.HTTPConnection(endpoint.hostname, endpoint.port)
    try:
        connection.request("GET", endpoint.path + suffix)
        response = connection.getresponse()
        return response.status, json.loads(response.read())
    finally:
        connection.close()


def test_platform_portal_catalog_submit_and_attempts(eval_endpoint, serve_portal):
    with eval_endpoint(auth_token=_CREDENTIAL) as (url, mock), serve_portal(
        eval_platform=EvalPlatform(url + "/docs", token=_CREDENTIAL)
    ) as request:
        code, catalog = request("GET", "/api/eval/catalog")
        assert code == 200 and [{k: row[k] for k in ("slug", "name", "task_count")} for row in catalog["suites"]] == mock.suites
        assert len(catalog["versions"]) == 4 and _CREDENTIAL not in json.dumps(catalog)
        for engine, history_model, gateway_model in (
            ("opencode", "myai/deepseek-v3.2", "myai/gateway-demo-model"),
            ("claude-code", "claude-sonnet-4-5", "gateway-demo-model"),
        ):
            suggestions = catalog["models"][engine]
            assert suggestions[0]["id"] == history_model and suggestions[0]["run_count"] > 0
            assert [row["id"] for row in suggestions].count(history_model) == 1
            assert suggestions[-1] == {"id": gateway_model, "run_count": 0, "last_used": None, "local": False}
        assert request("GET", f"/api/eval/tasks?suite={_SUITE}") == (
            200, {"short_ids": [task["short_id"] for task in mock.tasks[_SUITE]]}
        )
        data = _spec(variant="baseline", repeats=[1, 3], start_judge=True)
        assert request("POST", "/api/eval/runs", data)[0] == 403
        assert request("POST", "/api/eval/runs", {**data, "agent_engine": "pi"}, authorized=True)[0] == 400
        assert mock.run_posts == 0
        status, receipt = request("POST", "/api/eval/runs", data, authorized=True)
        assert status == 202 and receipt["status"] == "queued"
        assert mock.run_posts == 1
        runs = request("GET", f"/api/eval/runs?suite={_SUITE}")[1]["runs"]
        assert runs[1]["id"] == receipt["id"] and runs[1]["evaluation_id"] != receipt["id"]
        assert [run["repeat_index"] for run in runs[:2]] == [3, 1]
        assert all(run["tasks_subset"] == [_TASK] and run["variant"] == "baseline" for run in runs[:2])
        assert request("GET", f"/api/eval/runs?suite={_SUITE}&page=2") == (200, {"runs": []})
        evaluation = runs[-1]["evaluation_id"]
        assert request("GET", f"/api/eval/runs/{evaluation}")[1]["run"]["status"] == "done"
        assert request("GET", f"/api/eval/runs/{evaluation}/attempts")[1]["attempts"][0]["resolved"]
        status, body = request("POST", "/api/eval/runs", _spec(model="missing"), authorized=True)
        assert status == 422 and "body.model unknown model" in body["error"]


def test_portal_routes_share_holdout_confirmation_and_leave_history_readable(eval_endpoint, serve_portal):
    with eval_endpoint() as (url, mock), serve_portal(eval_platform=EvalPlatform(url)) as request:
        suite = "multi-swe-bench-java"
        selection = {"key": "formal", "suite": suite, "model": "gateway-demo-model"}
        route = "/api/eval/experiments"
        code, plan = request("POST", route + "/preview", selection, authorized=True)
        assert code == 200 and plan["tier"] == "holdout" and not plan["blocked"]
        experiment = {"selection": selection, "digest": plan["digest"], "request_id": "b" * 32}
        raw = _spec(eval_set=suite, tasks=[])
        custom = _portal_spec(eval_set=suite, tasks=[])
        for path, body in ((route, experiment), ("/api/eval/runs", raw), ("/api/batches", custom)):
            status, error = request("POST", path, body, authorized=True)
            assert status == 400 and "保留集" in error["error"]
        assert mock.run_posts == mock.upload_posts == 0
        unlock = {"checked": True, "slug": suite, "reason": "跨语言验收"}
        status, _ = request("POST", "/api/eval/runs", {**raw, "holdout": unlock}, authorized=True)
        assert status == 202 and mock.run_posts == 1
        assert request("GET", "/api/eval/runs?suite=" + suite)[1]["runs"]
        rows = {row["slug"]: row for row in request("GET", route)[1]["suites"]}
        assert "从空项目" in rows["zero2repo"]["note"]
        previous = rows[suite]["previous"]
        status, error = request("POST", route, {**experiment, "holdout": unlock}, authorized=True)
        assert status == 409 and previous["commit"] in error["error"] and previous["reason"] in error["error"]
        unlock["confirm_previous"] = previous["id"]
        code, held = request("POST", "/api/batches", {**custom, "holdout": unlock}, authorized=True)
        assert code == 202
        assert not request("GET", f"/api/jobs/{held['id']}")[1]["can_download_logs"]
        assert request("GET", f"/api/eval/jobs/{held['id']}/logs.zip")[0] == 403


def test_gateway_models_are_suggested_without_history(eval_endpoint, serve_portal, portal_config_root):
    with eval_endpoint(auth_token=_CREDENTIAL) as (url, mock):
        mock.runs.clear()
        client = EvalPlatform(url.removesuffix("/eval"), cookie=f"eval_token={_CREDENTIAL}")
        assert client.models()[0] == "deepseek-v3.2"
        with serve_portal(eval_platform=client) as request:
            status, catalog = request("GET", "/api/eval/catalog")
        assert status == 200 and "history_issue" not in catalog
        opencode = catalog["models"]["opencode"]
        claude = catalog["models"]["claude-code"]
        assert claude[0]["id"] == "deepseek-v3.2"
        assert [row["id"] for row in opencode] == [f'myai/{row["id"]}' for row in claude]
        assert all(row["run_count"] == 0 and not row["local"] for row in [*opencode, *claude])


@pytest.mark.parametrize("fault", ["404", "timeout", "non-json", "wrong-shape"])
def test_gateway_unavailable_does_not_break_catalog(eval_endpoint, serve_portal, monkeypatch, fault):
    with eval_endpoint() as (url, mock):
        client = EvalPlatform(url.removesuffix("/eval") if fault == "404" else url)
        original = client._opener.open
        timeouts = []

        def open_request(request, *, timeout):
            if urlsplit(request.full_url).path != "/llm/v1/models":
                return original(request, timeout=timeout)
            timeouts.append(timeout)
            if fault == "404":
                raise HTTPError(request.full_url, 404, "Not Found", {}, BytesIO())
            if fault == "timeout":
                raise URLError(TimeoutError())
            response = BytesIO(b"<html>" if fault == "non-json" else b'{"data": null}')
            response.status = 200
            return response

        monkeypatch.setattr(client._opener, "open", open_request)
        with serve_portal(eval_platform=client) as request:
            status, catalog = request("GET", "/api/eval/catalog")
        assert status == 200 and [{k: row[k] for k in ("slug", "name", "task_count")} for row in catalog["suites"]] == mock.suites
        assert len(timeouts) == 1 and 0 < timeouts[0] <= 5
        assert catalog["models"]["opencode"][0]["id"] == "myai/deepseek-v3.2"
        assert catalog["models"]["claude-code"][0]["id"] == "claude-sonnet-4-5"
        assert set(catalog) == {"suites", "models", "default_versions", "model_ids", "versions", "abilities"}
        assert catalog["abilities"] == [{"id": name, "needs": list(needs)} for name, needs in abilities.NEEDS.items()]


def test_gateway_models_do_not_follow_cross_origin_redirects(eval_endpoint, loopback_http):
    with eval_endpoint() as (other_url, _):
        class Redirect(BaseHTTPRequestHandler):
            def do_GET(self):
                assert self.path == "/llm/v1/models"
                assert self.headers["Authorization"] == f"Bearer {_CREDENTIAL}"
                self.send_response_only(302)
                self.send_header("Location", other_url.removesuffix("/eval") + "/llm/v1/models")
                self.end_headers()

        with loopback_http(Redirect) as port:
            client = EvalPlatform(f"http://127.0.0.1:{port}/eval", token=_CREDENTIAL)
            assert client.models() == []


def test_only_pinned_endpoint_can_be_discovered(monkeypatch):
    expected = "https://rsi.rnd.example.invalid/eval"
    monkeypatch.setattr(eval_settings, "_DEFAULT_ENDPOINT_SHA256", sha256(expected.encode()).hexdigest())
    monkeypatch.setattr(eval_settings, "_local_domains", lambda: iter(["example.invalid.other", "other.invalid"]))
    assert eval_settings.default_platform({"http://rsi.rnd.example.invalid/eval", expected + "/other"}) is None
    assert eval_settings.default_platform({expected}) == expected
    monkeypatch.setattr(eval_settings, "_local_domains", lambda: iter(["localhost", "DEV.Example.Invalid."]))
    assert eval_settings.default_platform(set()) == expected


def test_fresh_local_portal_has_ready_pair_without_saving_or_creating_a_job(
        monkeypatch, eval_endpoint, serve_portal, tmp_path):
    with eval_endpoint() as (url, mock):
        monkeypatch.setattr(eval_settings, "default_platform", lambda history: url)
        monkeypatch.setenv("ASES_EVAL_TOKEN", _CREDENTIAL)
        with serve_portal(auto_connect=True) as request:
            settings = request("GET", "/api/eval/settings")[1]
            assert settings["source"] == "automatic" and settings["base_url"] == url
            assert settings["auth"] == "none" and not settings["has_credential"]
            status, presets = request("GET", "/api/eval/experiments")
            assert status == 200 and presets["default_plan"]["attempts"] == 2
            assert presets["default_plan"]["key"] == "smoke"
            assert presets["default_plan"]["model"] == "myai/gateway-demo-model"
            assert request("POST", "/api/eval/experiments/preview", presets["defaults"],
                           authorized=True) == (200, presets["default_plan"])
            assert not request("GET", "/api/jobs")[1]["jobs"] and not mock.run_posts
            assert not (tmp_path / "jobs" / "eval-platform.json").exists()


def test_saved_and_explicit_connections_take_priority_over_automatic(monkeypatch, eval_endpoint, serve_portal):
    discover = Mock(side_effect=AssertionError("should not try discovery"))
    monkeypatch.setattr(eval_settings, "default_platform", discover)
    with eval_endpoint() as (saved, _), eval_endpoint() as (override, _):
        with serve_portal(auto_connect=True, eval_base_url="") as request:
            assert request("GET", "/api/eval/settings")[1]["source"] == "none"
            assert request("POST", "/api/eval/settings", _settings(saved), authorized=True)[0] == 200
        with serve_portal(auto_connect=True) as request:
            assert request("GET", "/api/eval/settings")[1]["base_url"] == saved
        monkeypatch.setenv("ASES_EVAL_BASE_URL", override)
        with serve_portal(auto_connect=True) as request:
            assert request("GET", "/api/eval/settings")[1]["base_url"] == override
    discover.assert_not_called()


def test_model_windows_support_numeric_strings_and_skip_invalid_fields(monkeypatch):
    client = EvalPlatform("https://example.invalid/eval")
    monkeypatch.setattr(client, "_object", Mock(return_value={"data": [
        {"id": "a", "context_window": "1048576"},
        {"id": "b", "context_window": True, "max_model_len": "200000"},
        {"id": "c", "context_length": "unknown"},
    ]}))
    assert client.model_windows() == {"a": 1_048_576, "b": 200_000, "c": None}


def test_portal_open_uses_the_bound_port_and_task_tab(monkeypatch):
    calls = []
    server = MagicMock()
    server.__enter__.return_value.server_port = 9876
    server.__enter__.return_value.serve_forever.side_effect = lambda: calls.append("serve")
    create = Mock(return_value=server)
    monkeypatch.setattr(portal, "make_server", create)
    monkeypatch.setattr(cli_compare, "_runtime", Mock(return_value=CompareRuntime()))
    monkeypatch.setattr(cli_compare, "profile_from_args", Mock(return_value=None))
    monkeypatch.setattr("webbrowser.open", calls.append)
    assert cli.main(["portal", "serve", "--port", "0", "--open"]) == 0
    assert create.call_args.kwargs["auto_connect"] is True
    assert calls == ["http://127.0.0.1:9876/#launch", "serve"]


def test_local_reanalysis_api_selects_only_the_review_model(monkeypatch, serve_portal):
    catalog = Mock(side_effect=[{"data": [{"id": "office/chat"}, {"id": "embed-only"}]},
                                ConnectionRefusedError("private details")])
    monkeypatch.setattr(eval_tasks.eval_diagnosis, "_inferhub", catalog)
    retry = Mock()
    monkeypatch.setattr(eval_tasks.EvalTasks, "retry_review", retry)
    job = "a" * 32
    route = f"/api/eval/experiments/{job}/diagnose"
    with serve_portal() as request:
        assert request("GET", "/api/eval/analysis-models") == (200, {"models": ["office/chat"]})
        code, response = request("GET", "/api/eval/analysis-models")
        assert code == 502 and "无法连接" in response["error"] and "private details" not in str(response)
        for invalid in ({"model": "other"}, {"analysis_model": None}, {"analysis_model": "a", "suite": "b"}):
            assert request("POST", route, invalid, authorized=True)[0] == 400
        retry.assert_not_called()
        assert request("POST", route, {"analysis_model": "office/chat"}, authorized=True) == (202, {"id": job})
        retry.assert_called_once_with(job, analysis_model="office/chat")
        assert request("POST", route, {}, authorized=True)[0] == 202
        retry.assert_called_with(job, analysis_model=None)


def test_disabled_platform_does_not_affect_portal(serve_portal):
    with serve_portal() as request:
        assert request("GET", "/api/jobs")[0] == 200
        status, settings = request("GET", "/api/eval/settings")
        assert status == 200 and not settings["configured"] and not settings["has_credential"]
        assert settings["source"] == "none"
        status, body = request("GET", "/api/eval/catalog")
        assert status == 503 and "尚未连接" in body["error"]


def test_saved_settings_are_private_and_activate_without_restart(eval_endpoint, serve_portal, tmp_path):
    with eval_endpoint(auth_token=_CREDENTIAL) as (url, _):
        data = _settings(url, auth="cookie", credential=f"eval_token={_CREDENTIAL}")
        path = tmp_path / "jobs" / "eval-platform.json"
        with serve_portal() as request:
            assert request("POST", "/api/eval/settings", data)[0] == 403
            assert request("POST", "/api/eval/settings/test", data, authorized=True,
                           headers={"Origin": "https://elsewhere.invalid"})[0] == 403
            assert not path.exists()
            status, saved = request("POST", "/api/eval/settings", data, authorized=True)
            assert status == 200 and saved["source"] == "local" and saved["configured"]
            assert saved["base_url"] == url and saved["auth"] == "cookie" and saved["has_credential"]
            assert "credential" not in saved and _CREDENTIAL not in json.dumps(saved)
            assert request("GET", "/api/eval/catalog")[0] == 200
            assert json.loads(path.read_text(encoding="utf-8"))["credential"] == data["credential"]
            if os.name == "posix":
                assert stat.S_IMODE(path.stat().st_mode) == 0o600
            reusing = _settings(url + "/docs", auth="cookie")
            assert request("POST", "/api/eval/settings/test", reusing, authorized=True)[1]["ok"]
            assert request("POST", "/api/eval/settings", reusing, authorized=True) == (200, saved)
            assert request("POST", "/api/eval/settings", {**reusing, "base_url": "https://other.invalid"},
                           authorized=True)[0] == 400
        with serve_portal() as request:
            assert request("GET", "/api/eval/settings") == (200, saved)
            assert request("GET", "/api/eval/catalog")[0] == 200


def test_environment_settings_override_disk_and_are_never_saved(eval_endpoint, serve_portal, monkeypatch, tmp_path):
    with eval_endpoint(auth_token=_CREDENTIAL) as (active, _), eval_endpoint(faults="empty") as (saved, _):
        monkeypatch.setenv("ASES_EVAL_BASE_URL", active)
        monkeypatch.setenv("ASES_EVAL_TOKEN", _CREDENTIAL)
        with serve_portal() as request:
            code, public = request("POST", "/api/eval/settings", _settings(saved), authorized=True)
            assert code == 200 and public["base_url"] == active and public["source"] == "environment"
            assert public["has_credential"] and _CREDENTIAL not in json.dumps(public)
            assert len(request("GET", "/api/eval/catalog")[1]["suites"]) == 9
        path = tmp_path / "jobs" / "eval-platform.json"
        assert _CREDENTIAL not in path.read_text(encoding="utf-8")
        monkeypatch.delenv("ASES_EVAL_BASE_URL")
        monkeypatch.delenv("ASES_EVAL_TOKEN")
        with serve_portal() as request:
            assert request("GET", "/api/eval/settings")[1]["base_url"] == saved
            assert request("GET", "/api/eval/catalog")[1]["suites"] == []


def test_environment_authentication_can_apply_to_the_saved_address(eval_endpoint, serve_portal, monkeypatch):
    with eval_endpoint(auth_token=_CREDENTIAL) as (url, _):
        with serve_portal() as request:
            assert request("POST", "/api/eval/settings", _settings(url), authorized=True)[0] == 200
            assert request("GET", "/api/eval/catalog")[0] == 401
        monkeypatch.setenv("ASES_EVAL_COOKIE", f"eval_token={_CREDENTIAL}")
        with serve_portal() as request:
            settings = request("GET", "/api/eval/settings")[1]
            assert settings["source"] == "environment" and settings["auth"] == "cookie"
            assert settings["base_url"] == url and settings["has_credential"]
            assert request("GET", "/api/eval/catalog")[0] == 200


def test_remote_portal_cannot_read_test_or_save_connection_settings(serve_portal, monkeypatch):
    from ases import portal

    monkeypatch.setattr(portal, "_loopback", lambda _host: False)
    with serve_portal(allow_remote=True) as request:
        assert request("GET", "/api/eval/settings")[0] == 403
        for suffix in ("", "/test"):
            assert request("POST", "/api/eval/settings" + suffix, {}, authorized=True)[0] == 403


def test_connection_test_gives_a_result_per_step(eval_endpoint, refused_connection, serve_portal):
    cases = {
        "refused": ([False] * 5, "拒绝连接"),
        "wrong token": ([True, False, False, False, False], "HTTP 401"),
        "redirect": ([True, False, False, False, False], "平台要求单点登录跳转，请改用 token 或 Cookie"),
        "ok": ([True] * 5, "9 套评测集"),
    }
    with eval_endpoint(auth_token=_CREDENTIAL) as (active, _), eval_endpoint(faults="302") as (redirect, _):
        inputs = {"refused": _settings(refused_connection), "wrong token": _settings(active, auth="bearer", credential="wrong"),
                  "redirect": _settings(redirect), "ok": _settings(active, auth="bearer", credential=_CREDENTIAL)}
        with serve_portal() as request:
            for case, (passes, reason) in cases.items():
                status, result = request("POST", "/api/eval/settings/test", inputs[case], authorized=True)
                assert status == 200 and result["ok"] == all(passes)
                assert [x["id"] for x in result["steps"]] == ["address", "auth", "suites", "versions", "runs"]
                assert [x["ok"] for x in result["steps"]] == passes
                output = json.dumps(result, ensure_ascii=False)
                assert reason in output and _CREDENTIAL not in output
            assert request("GET", "/api/eval/settings")[1]["source"] == "none"


def test_unknown_response_shape_describes_keys_only_and_limits_preview(eval_endpoint, serve_portal, monkeypatch):
    original = MockEvalPlatform._get
    private_value = "server-only-example-value"

    def bad_shape(self, path, query, *, empty):
        if path == "/api/eval-sets":
            return 200, {"unexpected": {"name": private_value, "auth": _CREDENTIAL},
                         "metadata" * 80: "also private", "past-limit": "ignore"}
        return original(self, path, query, empty=empty)

    monkeypatch.setattr(MockEvalPlatform, "_get", bad_shape)
    with eval_endpoint(auth_token=_CREDENTIAL) as (url, _), serve_portal() as request:
        status, result = request("POST", "/api/eval/settings/test",
                                 _settings(url, auth="bearer", credential=_CREDENTIAL), authorized=True)
        assert status == 200 and not result["ok"]
        address, auth, suites, versions, runs = result["steps"]
        assert all(step["ok"] for step in (address, auth, versions, runs))
        assert not suites["ok"]
        message = suites["reason"]
        shape = message.split("字段结构为 ")[1].split("。请核对")[0]
        assert len(shape) == 200 and '"unexpected": {"name", "auth"}' in shape
        assert private_value not in message and _CREDENTIAL not in message and "past-limit" not in message


def test_platform_records_cannot_echo_a_cookie_value(eval_endpoint, serve_portal, monkeypatch):
    original = MockEvalPlatform._get

    def reflected(self, path, query, *, empty):
        if path == "/api/runs":
            return 200, [{"id": 1, "remark": f"Server reflected {_CREDENTIAL}", "set-cookie": "other-session-value"}]
        return original(self, path, query, empty=empty)

    monkeypatch.setattr(MockEvalPlatform, "_get", reflected)
    with eval_endpoint(auth_token=_CREDENTIAL) as (url, _), serve_portal(
        eval_platform=EvalPlatform(url, cookie=f"eval_token={_CREDENTIAL}; theme=light")
    ) as request:
        status, result = request("GET", "/api/eval/runs")
        assert status == 200
        assert _CREDENTIAL not in json.dumps(result) and "other-session-value" not in json.dumps(result)


def test_client_does_not_follow_platform_redirects_or_expose_credentials(eval_endpoint):
    with eval_endpoint(faults="302") as (url, _):
        client = EvalPlatform(url, token=_CREDENTIAL)
        with pytest.raises(EvalPlatformError, match="HTTP 302") as error:
            client.tasks(_SUITE)
        assert _CREDENTIAL not in str(error.value)
        with pytest.raises(EvalPlatformError, match="单个标识符"):
            client.tasks("../../versions")
        with pytest.raises(EvalPlatformError) as blocked:
            list(client.archive_chunks(123, "log"))
        assert blocked.value.http_status == 302 and _CREDENTIAL not in str(blocked.value)


def test_raw_archive_flags_short_reads_without_discarding_downloaded_bytes(loopback_http):
    class ShortLog(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Length", "500")
            self.end_headers()
            self.wfile.write(b"partial log\x00\xff")

    with loopback_http(ShortLog) as port:
        client = EvalPlatform(f"http://127.0.0.1:{port}/eval")
        stream = client.archive_chunks(123, "log")
        assert next(stream) == b"partial log\x00\xff"
        with pytest.raises(EvalPlatformError, match="未取全"):
            next(stream)
        with pytest.raises(EvalPlatformError):
            list(client.archive_chunks(123, "model-io", aid="1", item="../other"))
        with pytest.raises(EvalPlatformError):
            list(client.archive_chunks(123, "settings"))


@pytest.mark.parametrize("direct", [False, True])
@pytest.mark.parametrize("cli_package", [False, True])
def test_cli_register_upload_and_submit_on_demo_platform(eval_endpoint, tmp_path, monkeypatch, capsys, direct, cli_package):
    binary = tmp_path / "opencode-fixture"
    content = bytes(range(256)) * 4097
    binary.write_bytes(content)
    with eval_endpoint() as (url, mock):
        post = mock._post

        def require_multipart(path, raw, content_type):
            if path.endswith("/artifacts"):
                assert content_type.startswith("multipart/form-data;")
                assert b'form-data; name="file"' in raw[:256]
            return post(path, raw, content_type)

        monkeypatch.setattr(mock, "_post", require_multipart)
        if direct:
            url = url.removesuffix("/eval")
            assert EvalPlatform(url).base_url == url
        monkeypatch.setenv("ASES_EVAL_BASE_URL", url)
        assert cli.main(["eval", "register-version", "test-opencode", "--engine", "opencode", "--notes", "test"]) == 0
        version = json.loads(capsys.readouterr().out)
        assert version["notes"] == "test"
        with pytest.raises(EvalPlatformError, match="上传"):
            EvalPlatform(url).submit(_spec(version="test-opencode"))
        options = ["--cli-package"] if cli_package else []
        assert cli.main(["eval", "upload-binary", str(version["id"]), str(binary), "--confirm-upload", *options]) == 0
        assert bool(EvalPlatform(url).versions()[0].get("has_cli_package")) == cli_package
        receipt = json.loads(capsys.readouterr().out)
        assert receipt["bytes"] == len(content) and receipt["sha256"] == sha256(content).hexdigest()
        assert cli.main(["eval", "submit", "--suite", _SUITE, "--version", "test-opencode",
                         "--engine", "opencode", "--model", "myai/deepseek-v3.2", "--kind", "tuning",
                         "--remark", "single task", "--task", _TASK]) == 0
        receipt = json.loads(capsys.readouterr().out)
        assert receipt["status"] == "queued"
        assert "evaluation_id" not in receipt
        spec = mock.runs[9000 + receipt["id"]].spec
        assert (spec["repeat_index"], spec["model"], spec["kind"], spec["remark"]) == (
            1, "myai/deepseek-v3.2", "tuning", "single task")


def test_mock_server_cli_uses_explicit_options(monkeypatch):
    from ases import eval_mock

    settings = {}

    def serve(host, port, **options):
        settings.update(host=host, port=port, **options)

    monkeypatch.setattr(eval_mock, "serve", serve)
    monkeypatch.setenv("ASES_EVAL_MOCK_FAULTS", "wrapped")
    assert cli.main(["eval", "mock-server", "--port", "0", "--speed", "5"]) == 0
    assert settings == {"host": "127.0.0.1", "port": 0, "speed": 5, "auth_token": "", "faults": "wrapped"}


def test_batch_dispatch_collects_results_without_browser_and_keeps_them_after_restart(serve_portal, eval_endpoint, monkeypatch):
    monkeypatch.setattr(eval_tasks, "_POLL", .02)
    with eval_endpoint(speed=200) as (url, mock), serve_portal(eval_platform=EvalPlatform(url)) as request:
        payload = _portal_spec(repeats=[1, 2], request_id="a" * 32)
        assert request("POST", "/api/batches", payload)[0] == 403
        code, created = request("POST", "/api/batches", payload, authorized=True)
        assert code == 202 and created["id"] == payload["request_id"]
        assert request("POST", "/api/batches", payload, authorized=True) == (202, created)
        assert request("POST", "/api/batches", {**payload, "model": "changed"}, authorized=True)[0] == 409
        job_id = created["id"]
        _wait_for(lambda: request("GET", f"/api/jobs/{job_id}")[1]["finished_at"])
        assert mock.run_posts == 2

    with serve_portal() as request:
        for path, key in (("/api/jobs", "jobs"), ("/api/batches", "batches")):
            history = request("GET", path)[1][key]
            assert [(j["id"], j["kind"], j["status"]) for j in history] == [(job_id, "eval", "done")]
        status, job = request("GET", f"/api/jobs/{job_id}/report")
        assert status == 200 and job["finished_at"] and not job["can_sync"]
        assert request("GET", f"/api/batches/{job_id}") == (200, job)
        assert all(r["evaluation_id"] != r["registration_id"] for r in job["rounds"])
        assert [r["attempts"][0]["resolved"] for r in job["rounds"]] == [True, False]
        for row in job["rounds"]:
            assert row["attempts"][0]["short_id"] == _TASK and row["run"]["tokens_total"] == 1804
            assert row["events"][-1]["message"] == "判题完成。" and row["synced_at"]


def test_progress_route_only_schedules_reads_for_existing_runs(eval_endpoint, serve_portal, monkeypatch):
    remote_time, clock = [0.0], _fake_clock(monkeypatch)
    with eval_endpoint(clock=lambda: remote_time[0]) as (url, mock), serve_portal(eval_platform=EvalPlatform(url)) as request:
        ident = request("POST", "/api/batches", _portal_spec(), authorized=True)[1]["id"]
        path = f"/api/eval/jobs/{ident}/refresh-progress"
        def snapshot():
            return request("GET", f"/api/jobs/{ident}")[1]["rounds"][0]

        _wait_for(lambda: snapshot()["synced_at"])
        assert request("POST", path, {})[0] == 403
        assert request("POST", path, {"evaluation_id": 77}, authorized=True)[0] == 400
        clock[0] += 1
        remote_time[0] = 4
        assert request("POST", path, {}, authorized=True) == (202, {"queued": 1})
        _wait_for(lambda: snapshot()["status"] == "running")
        assert snapshot()["live"]["change"] == "status"
        remote_time[0] = 10
        clock[0] += 1
        assert request("POST", path, {}, authorized=True) == (202, {"queued": 1})
        _wait_for(lambda: snapshot()["phase"] == "complete")
        assert request("POST", path, {}, authorized=True) == (202, {"queued": 0})
        assert mock.run_posts == 1


def test_in_flight_job_keeps_its_original_connection_across_swap_and_restart(eval_endpoint, serve_portal, monkeypatch):
    remote_time, worker_time = [0.0], _fake_clock(monkeypatch)
    with eval_endpoint(clock=lambda: remote_time[0], auth_token=_CREDENTIAL) as (original, old), \
         eval_endpoint(clock=lambda: remote_time[0]) as (replacement, new):
        with serve_portal() as request:
            request("POST", "/api/eval/settings", _settings(original, auth="bearer", credential=_CREDENTIAL),
                    authorized=True)
            original_id = request("POST", "/api/batches", _portal_spec(), authorized=True)[1]["id"]
            original_path = f"/api/jobs/{original_id}"
            _wait_for(lambda: request("GET", original_path)[1]["rounds"][0]["evaluation_id"])
            assert not request("GET", original_path)[1]["finished_at"]
            assert request("POST", "/api/eval/settings", _settings(replacement), authorized=True)[0] == 200
            assert request("GET", original_path)[1]["can_sync"]
            replacement_id = request("POST", "/api/batches", _portal_spec(), authorized=True)[1]["id"]
            _wait_for(lambda: new.run_posts == 1)
            assert old.run_posts == 1

        remote_time[0] = 10
        worker_time[0] += 60
        with serve_portal() as request:
            assert request("GET", "/api/eval/settings")[1]["base_url"] == replacement
            _wait_for(lambda: request("GET", original_path)[1]["finished_at"])
            _wait_for(lambda: request("GET", f"/api/jobs/{replacement_id}")[1]["finished_at"])
            assert request("GET", original_path)[1]["rounds"][0]["events"][-1]["event_type"] == "done"
            aid = request("GET", original_path)[1]["rounds"][0]["attempts"][0]["id"]
            observation = f"/api/eval/jobs/{original_id}/1/attempts/{aid}"
            assert request("GET", observation + "/trace")[1]["source"] == "agent_log"
            assert old.run_posts == new.run_posts == 1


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

        def _post_authorized_round(self, data, *, authorized_suite):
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
    job = tasks.submit({"eval_set": _SUITE, "agent_engine": "opencode", "version": "v", "model": "m"})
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

    with eval_endpoint() as (url, mock):
        tasks = EvalTasks(tmp_path / "eval.sqlite3", EvalPlatform(url))
        job = tasks.submit(_spec(model="missing"))
        assert tasks.sync_once() and not tasks.sync_once()
        snapshot = tasks.get(job)
        assert snapshot["status"] == "failed" and snapshot["finished_at"]
        assert "body.model unknown model" in snapshot["rounds"][0]["error"]
        assert mock.run_posts == 1


@pytest.mark.parametrize("engine", ["opencode", "claude-code"])
def test_missing_program_rejection_reaches_portal_task_detail(eval_endpoint, serve_portal, engine):
    with eval_endpoint() as (url, mock):
        client = EvalPlatform(url)
        version = client.register_version("pending-upload", engine)
        assert version["file_size"] is None
        with serve_portal(eval_platform=client) as request:
            status, catalog = request("GET", "/api/eval/catalog")
            pending = next(row for row in catalog["versions"] if row["label"] == version["label"])
            assert status == 200 and pending["binary_missing"]
            assert catalog["default_versions"][engine] != version["label"]

            model = "myai/deepseek-v3.2" if engine == "opencode" else "claude-sonnet-4-5"
            status, receipt = request("POST", "/api/batches",
                                      _portal_spec(version=version["label"], agent_engine=engine, model=model),
                                      authorized=True)
            assert status == 202
            path = "/api/jobs/" + receipt["id"]
            _wait_for(lambda: request("GET", path)[1]["finished_at"])
            status, job = request("GET", path)
            assert status == 200 and job["status"] == "failed"
            assert job["rounds"][0]["error"] == "评测平台返回 HTTP 422。请先上传这个版本的程序"
            assert mock.run_posts == 1


@pytest.mark.parametrize("status", [401, 403])
def test_submit_auth_error_preserves_redacted_platform_detail(eval_endpoint, monkeypatch, status):
    with eval_endpoint() as (url, mock):
        monkeypatch.setattr(mock, "_post", lambda *_: (status, {"detail": f"此凭据无权提交：{_CREDENTIAL}"}))
        with pytest.raises(EvalPlatformError) as error:
            EvalPlatform(url, token=_CREDENTIAL).submit(_spec())
        assert error.value.status == status
        assert "请检查鉴权配置" in str(error.value) and "此凭据无权提交" in str(error.value)
        assert _CREDENTIAL not in str(error.value)


def test_running_job_keeps_last_results_on_outage_and_only_resumes_on_original_platform(tmp_path, monkeypatch):
    from ases import eval_tasks

    clock = [1000]
    monkeypatch.setattr(eval_tasks, "time", lambda: clock[0])

    class Platform:
        base_url = "https://a.invalid/eval"
        submission = staticmethod(EvalPlatform.submission)
        status = "running"
        result_available = True

        def _post_authorized_round(self, data, *, authorized_suite):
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
    job = tasks.submit({"eval_set": _SUITE, "agent_engine": "opencode", "version": "v", "model": "m"})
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


def _fake_clock(monkeypatch):
    from ases import eval_tasks

    clock = [1000.0]
    monkeypatch.setattr(eval_tasks, "time", lambda: clock[0])
    return clock


class _FakePlatform:
    base_url = "https://fixture.invalid/eval"
    submission = staticmethod(EvalPlatform.submission)

    def __init__(self):
        self.posts, self.reads = [], 0


@pytest.mark.parametrize("separate_ids", [False, True])
def test_receipt_id_can_address_a_run_without_confusing_overlapping_ids(tmp_path, separate_ids):
    class Platform(_FakePlatform):
        def _post_authorized_round(self, data, *, authorized_suite):
            self.posts.append(data)
            return {"id": 17}

        def run(self, eid):
            label = "another run" if separate_ids and eid == 17 else self.posts[0]["label"]
            return {"label": label, "status": "done", "task_count": 1}

        def runs(self, *, suite, page):
            assert separate_ids
            return [{"id": 17, "evaluation_id": 81, "label": self.posts[0]["label"]}]

        def attempts(self, eid):
            assert eid == (81 if separate_ids else 17)
            return [{"resolved": True}]

        def events(self, eid):
            return []

    tasks = eval_tasks.EvalTasks(tmp_path / "tasks.sqlite3", Platform())
    job = tasks.submit(_spec())
    assert tasks.sync_once() and tasks.sync_once() and tasks.sync_once()
    assert tasks.get(job)["status"] == "done"


def test_unsent_dispatch_is_retried_and_a_lost_dispatch_ends_with_an_actionable_error(tmp_path, monkeypatch):
    from ases.eval_tasks import EvalTasks

    clock = _fake_clock(monkeypatch)

    class Refused(_FakePlatform):
        down = True

        def _post_authorized_round(self, data, *, authorized_suite):
            self.posts.append(data)
            if self.down:
                raise EvalPlatformError("无法连接评测平台。", status=502, unsent=True)
            return {"id": 3, "evaluation_id": 4, "status": "queued"}

    client = Refused()
    tasks = EvalTasks(tmp_path / "a.sqlite3", client)
    job = tasks.submit({"eval_set": _SUITE, "agent_engine": "opencode", "version": "v", "model": "m"})
    assert tasks.sync_once()
    assert tasks.get(job)["status"] == "queued" and "无法连接" in tasks.get(job)["rounds"][0]["error"]
    client.down = False
    clock[0] += 60
    assert tasks.sync_once()
    assert len(client.posts) == 2 and tasks.get(job)["rounds"][0]["evaluation_id"] == 4

    class Lost(_FakePlatform):
        def _post_authorized_round(self, data, *, authorized_suite):
            self.posts.append(data)
            raise EvalPlatformError("连接中断", status=502)

        def runs(self, *, suite, page):
            return []

    client = Lost()
    tasks = EvalTasks(tmp_path / "b.sqlite3", client)
    job = tasks.submit({"eval_set": _SUITE, "agent_engine": "opencode", "version": "v", "model": "m"})
    for _ in range(30):
        clock[0] += 60
        tasks.sync_once()
    result = tasks.get(job)
    assert len(client.posts) == 1 and result["finished_at"] and result["status"] == "failed"
    assert result["rounds"][0]["label"] in result["rounds"][0]["error"]
    assert not tasks.sync_once()


def test_unsent_rate_limited_dispatch_is_retried(tmp_path, monkeypatch):
    from ases.eval_tasks import EvalTasks

    clock = _fake_clock(monkeypatch)

    class Busy(_FakePlatform):
        def _post_authorized_round(self, data, *, authorized_suite):
            self.posts.append(data)
            if len(self.posts) == 1:
                raise EvalPlatformError("评测平台返回 HTTP 429。", status=429, unsent=True)
            return {"id": 3, "evaluation_id": 4, "status": "queued"}

    client = Busy()
    tasks = EvalTasks(tmp_path / "a.sqlite3", client)
    job = tasks.submit({"eval_set": _SUITE, "agent_engine": "opencode", "version": "v", "model": "m"})
    assert tasks.sync_once() and not tasks.get(job)["finished_at"]
    clock[0] += 60
    assert tasks.sync_once() and tasks.get(job)["rounds"][0]["evaluation_id"] == 4


def test_subset_run_finishes_and_missing_results_do_not_block_forever(tmp_path, monkeypatch):
    from ases.eval_tasks import EvalTasks

    clock = _fake_clock(monkeypatch)

    class Finished(_FakePlatform):
        attempts_rows = [{"short_id": "a", "resolved": False}]

        def _post_authorized_round(self, data, *, authorized_suite):
            return {"id": 1, "evaluation_id": 2, "status": "queued"}

        def run(self, eid):
            return {"status": "done", "task_count": 20}  # the whole set, not the chosen subset

        def attempts(self, eid):
            return self.attempts_rows

        def events(self, eid):
            return []

    client = Finished()
    tasks = EvalTasks(tmp_path / "a.sqlite3", client)
    subset = tasks.submit({"eval_set": _SUITE, "agent_engine": "opencode", "version": "v", "model": "m",
                           "tasks": ["a"]})
    assert tasks.sync_once() and tasks.sync_once()
    assert tasks.get(subset)["status"] == "done" and tasks.get(subset)["finished_at"]

    whole = tasks.submit({"eval_set": _SUITE, "agent_engine": "opencode", "version": "v", "model": "m"})
    for _ in range(4):
        clock[0] += 60
        tasks.sync_once()
    assert not tasks.get(whole)["finished_at"] and "1/20" in tasks.get(whole)["rounds"][0]["error"]
    for _ in range(10):
        clock[0] += 60
        tasks.sync_once()
    result = tasks.get(whole)
    assert result["finished_at"] and "1/20" in result["rounds"][0]["error"]
    assert result["rounds"][0]["attempts"] == client.attempts_rows


def test_active_round_reads_results_only_when_the_run_changes_or_a_minute_passes(tmp_path, monkeypatch):
    from ases.eval_tasks import EvalTasks

    clock = _fake_clock(monkeypatch)

    class Long(_FakePlatform):
        detail = {"status": "running", "task_count": 500}
        attempt_reads = 0

        def _post_authorized_round(self, data, *, authorized_suite):
            return {"id": 1, "evaluation_id": 2, "status": "queued"}

        def run(self, eid):
            return dict(self.detail)

        def attempts(self, eid):
            self.attempt_reads += 1
            return []

        def events(self, eid):
            return []

    client = Long()
    tasks = EvalTasks(tmp_path / "a.sqlite3", client)
    tasks.submit({"eval_set": _SUITE, "agent_engine": "opencode", "version": "v", "model": "m"})
    end = clock[0] + 600
    while clock[0] < end:
        clock[0] += 1
        while tasks.sync_once():
            pass
    assert client.attempt_reads <= 11
    reads = client.attempt_reads
    client.detail = {**client.detail, "resolved_count": 1}
    clock[0] += 15
    assert tasks.sync_once() and client.attempt_reads == reads + 1


def test_tasks_database_from_the_first_version_is_upgraded(tmp_path):
    import sqlite3

    from ases.eval_tasks import EvalTasks

    path = tmp_path / "old.sqlite3"
    with sqlite3.connect(path) as db:
        db.execute("""CREATE TABLE rounds (
            job TEXT NOT NULL, rep INTEGER NOT NULL, label TEXT NOT NULL, phase TEXT NOT NULL,
            due REAL, ticket TEXT, registration INTEGER, evaluation INTEGER, page INTEGER DEFAULT 1,
            status TEXT NOT NULL, detail TEXT DEFAULT '{}', attempts TEXT DEFAULT '[]',
            events TEXT DEFAULT '[]', error TEXT DEFAULT '', events_error TEXT DEFAULT '',
            synced REAL, finished REAL, PRIMARY KEY (job, rep))""")
    EvalTasks(path, None)
    EvalTasks(path, None)
    with sqlite3.connect(path) as db:
        assert "waiting" in {column[1] for column in db.execute("PRAGMA table_info(rounds)")}


def test_connection_refused_is_reported_as_unsent(refused_connection):
    with pytest.raises(EvalPlatformError) as error:
        EvalPlatform(refused_connection).submit(_spec())
    assert error.value.unsent and "可能未知" not in str(error.value)


def test_mock_platform_lifecycle_and_wrapped_reads(eval_endpoint):
    clock = [0.0]
    with eval_endpoint(speed=2, clock=lambda: clock[0], faults="wrapped") as (url, mock):
        client = EvalPlatform(url)
        assert len(client.suites()) == 9 and sum(row["task_count"] for row in client.suites()) == 1482
        assert client.model_windows()["gateway-demo-model"] == 1_000_000
        perf = {row["short_id"] for row in client.tasks("perf-acceptance")}
        assert len(perf) == 12 and {"perf-01", "perf-02", "perf-03", "perf-04", "expr-try-catch-errors"} <= perf
        assert len(client.versions()) == 4 and len(client.runs()) == 20
        assert len(client.tasks(_SUITE)) == 20
        assert _mock_response(url, "/api/eval-sets?fault=empty") == (200, {"items": []})
        assert _mock_response(url, "/api/versions?wrap=data")[1]["data"] == client.versions()
        assert _mock_response(url, "/api/runs?wrap=results")[1]["results"] == client.runs()
        assert _mock_response(url, "/api/runs?fault=401")[0] == 401
        assert _mock_response(url, "/api/runs?fault=302")[0] == 302

        selected = [task["short_id"] for task in client.tasks(_SUITE)[:3]]
        receipt = client.submit(_spec(tasks=selected))
        run = client.runs()[0]
        assert run["id"] == receipt["id"] and mock.run_posts == 1 and run["simulated"]
        evaluation = run["evaluation_id"]
        assert client.run(evaluation)["status"] == "queued" and client.attempts(evaluation) == []
        clock[0] = 1
        assert client.run(evaluation)["status"] == "running"
        clock[0] = 3
        assert client.run(evaluation)["status"] == "judging"
        clock[0] = 4.5
        assert client.run(evaluation)["status"] == "done"
        assert [row["resolved"] for row in client.attempts(evaluation)] == [True, False, None]
        assert all(row["simulated"] for row in client.attempts(evaluation))
        assert client.attempts(evaluation)[2]["status"] == "error"
        assert [event["event_type"] for event in client.events(evaluation)] == ["queued", "running", "judging", "done"]


def test_mock_streams_agent_upload_and_discards_binary(tmp_path, eval_endpoint):
    package = tmp_path / "agent"
    with eval_endpoint() as (url, mock):
        client = EvalPlatform(url)
        version = client.register_version("pilot", "opencode")["id"]
        package.write_bytes(b"small fixture")
        client.upload_binary(str(version), package)
        with zipfile.ZipFile(package, "w") as archive:
            archive.writestr("ases/runtime", bytes(range(256)) * 8192)
            archive.writestr(f"ases/{abilities.CONFIG_FILE}", json.dumps({"abilities": ["map"]}))
        result = client.upload_binary(str(version), package)
        assert result["sha256"] == sha256(package.read_bytes()).hexdigest()
        assert result["bytes"] == package.stat().st_size
        assert mock.version_abilities[version] == ("map",)
        assert version not in mock.uploads
        # A truncated closing boundary must not replace the last valid version.
        incomplete = b'--test\r\nContent-Disposition: form-data; name="file"\r\n\r\nabc\r\n--test-'
        with pytest.raises(ValueError):
            mock._post(f"/api/versions/{version}/artifacts", incomplete, "multipart/form-data; boundary=test")
        assert mock.upload_posts == 2 and client.versions()[0]["file_sha256"] == result["sha256"]


def test_content_limits_path_segments_and_literal_and_pattern_redaction(monkeypatch):
    assert eval_platform.PREVIEW_BYTES == 2 * 1024**2 and eval_platform.DOWNLOAD_BYTES == 64 * 1024**2
    head = b"Authorization: Bearer synthetic-model-fixture\napi_key='synthetic-key-fixture'\n"
    preview_limit = len(head) + 8
    monkeypatch.setattr(eval_platform, "PREVIEW_BYTES", preview_limit)
    monkeypatch.setattr(eval_platform, "DOWNLOAD_BYTES", 160)
    client = EvalPlatform("http://127.0.0.1", token=_CREDENTIAL)
    raw = head + _CREDENTIAL.encode() + b"\n" + b"a" * 100
    calls = []

    class Response(BytesIO):
        def read(self, limit):
            calls.append(limit)
            return super().read(limit)

    def open_request(request, **kwargs):
        calls.append(urlsplit(request.full_url).path)
        response = Response(raw)
        response.status, response.headers = 200, {"Content-Length": str(len(raw))}
        return response

    monkeypatch.setattr(client._opener, "open", open_request)
    preview = client.artifact(1, 2, 3)
    download = client.model_io_file(1, 2, "turns space.json", download=True)
    assert calls == ["/api/runs/1/attempts/2/artifacts/3", preview_limit + 1,
                     "/api/runs/1/attempts/2/model-io/turns%20space.json", 161]
    assert all(row.clipped and row.size == len(raw) and b"synthetic" not in row.data for row in (preview, download))
    assert _CREDENTIAL[:8] not in preview.text and preview.text.count("[REDACTED]") == 3
    assert _CREDENTIAL.encode() not in download.data and download.text.count("[REDACTED]") == 3
    for value in ("", "..", "nested/file", "nested\\file", "%2fetc", "new\nline", True, {}):
        with pytest.raises(EvalPlatformError):
            client.artifact(1, value, 3)
        with pytest.raises(EvalPlatformError):
            client.model_io_file(1, 2, value)
    assert len(calls) == 4


def test_share_archive_is_local_only_ready_only_and_does_not_fetch_raw_data(serve_portal, monkeypatch):
    job_id = "b" * 32
    route = f"/api/eval/jobs/{job_id}/diagnostics.zip"
    text_route = route.replace(".zip", ".txt")
    job = {"spec": {"eval_set": "perf-acceptance"}, "diagnosis": {"status": "running"}}
    monkeypatch.setattr(eval_tasks.EvalTasks, "get", lambda self, ident: job)
    with serve_portal() as request:
        assert request("GET", route)[0] == 404
        assert request("GET", text_route)[0] == 404
        job["diagnosis"] = {"status": "ready", "performance": {"panels": [{"rows": [{"native": True}]}]}}
        code, data, headers = request("GET", route, include_headers=True)
        assert code == 200 and headers["Content-Type"] == "application/zip"
        assert headers["Content-Disposition"] == 'attachment; filename="ases-diagnostics.zip"'
        assert headers["Cache-Control"] == "no-store" and headers["Cross-Origin-Resource-Policy"] == "same-origin"
        with zipfile.ZipFile(BytesIO(data)) as z:
            assert z.testzip() is None and "metrics.json" in z.namelist()
        code, text, headers = request("GET", text_route, include_headers=True)
        assert code == 200 and headers["Content-Type"] == "text/plain; charset=utf-8"
        assert headers["Content-Disposition"] == 'attachment; filename="ases-diagnostics.txt"'
        assert headers["Cache-Control"] == "no-store" and headers["Cross-Origin-Resource-Policy"] == "same-origin"
        assert "OpenCode" in text and job_id not in text
        endpoint = "/api/jobs/" + job_id
        assert "optimization_report" not in request("GET", endpoint)[1]
        job["finished_at"] = 1
        public = request("GET", endpoint)[1]["optimization_report"]
        assert public["text"] == text and public["id"] == sha256(text.encode()).hexdigest()[:16]
        assert request("GET", text_route + "?raw=1")[0] == 400
        assert request("GET", text_route, headers={"Sec-Fetch-Site": "cross-site"})[0] == 403
        assert request("GET", route + "?raw=1")[0] == 400
        assert request("GET", route, headers={"Sec-Fetch-Site": "cross-site"})[0] == 403
        job["experiment"] = {"formal": True}
        assert request("GET", route)[0] == 403
        assert request("GET", text_route)[0] == 403
        assert "optimization_report" not in request("GET", endpoint)[1]


def test_dsh_package_matches_read_only_desktop_check(serve_portal, monkeypatch, tmp_path):
    from ases import eval_loop
    from test_eval_performance import Platform, pair, review

    plan, arms, traces = pair()
    arms[0]["rounds"][0]["attempts"][0]["agent_exit"] = 0
    trace = traces["full"][(1, "20")]
    trace.update(failed=False, subtype="success")
    trace.pop("stop_code", None)
    plan.update(formal=False, attempts=2, digest="a" * 64, inferhub=False)
    diagnosis = review(plan, arms, traces, client=Platform())
    job = dict(id="b" * 32, spec={"eval_set": "perf-acceptance"}, experiment=plan, status="done",
               finished_at=1, diagnosis={**diagnosis, "status": "ready"}, arms=arms)
    members = {a["id"]: a for a in arms}
    monkeypatch.setattr(eval_tasks.EvalTasks, "get", lambda self, ident: members.get(ident, job.copy()))
    monkeypatch.setattr(eval_tasks.EvalTasks, "round_connection", Mock(side_effect=EvalPlatformError("offline")))
    monkeypatch.setattr(eval_loop, "ROOT", tmp_path / "desktop")
    with serve_portal() as request:
        monkeypatch.setattr(eval_loop, "_get", lambda path: json.dumps(request("GET", path)[1]).encode())
        result = eval_loop.collect(job["id"], plan=plan["digest"], dsh=True)
        assert result["state"] == "READY"
        code, data = request("GET", f"/api/eval/jobs/{job['id']}/logs.zip")
        assert code == 200
        with zipfile.ZipFile(BytesIO(data)) as archive:
            assert archive.testzip() is None
            evidence = archive.read("DSH-EVIDENCE.txt")
            assert sha256(evidence).hexdigest()[:16] == result["report_id"]
            assert b"private-task" not in evidence and b"private-task" in archive.read("report.json")
            manifest = json.loads(archive.read("manifest.json"))
            assert manifest["job_id"] == job["id"]
            assert {i["reason"] for i in manifest["issues"]} == {"platform_unavailable"}


def test_portal_raw_logs_archive_is_local_read_only_and_unclipped(eval_endpoint, serve_portal, monkeypatch):
    from ases import eval_mock

    artifacts = eval_mock._attempt_artifacts
    traces = [("trace", "trace.jsonl", '{"name":"compose","args":{"step":1}}\n'),
              ("trace", "trace.spans.json", '{"steps":[{"step":1,"context":[]}]}\n')]
    monkeypatch.setattr(eval_mock, "_attempt_artifacts", lambda run, attempt: artifacts(run, attempt) + traces)
    monkeypatch.setattr(eval_tasks, "_POLL", .02)
    with eval_endpoint(speed=200, auth_token=_CREDENTIAL) as (url, mock), \
            serve_portal(eval_platform=EvalPlatform(url, token=_CREDENTIAL)) as request:
        code, received = request("POST", "/api/batches", _portal_spec(tasks=["pro-21-01"]), authorized=True)
        assert code == 202
        job = received["id"]
        path = f"/api/eval/jobs/{job}/logs.zip"
        _wait_for(lambda: request("GET", f"/api/jobs/{job}")[1]["finished_at"])
        snapshot = request("GET", f"/api/jobs/{job}")[1]
        assert snapshot["can_download_logs"]
        assert request("GET", path, headers={"Sec-Fetch-Site": "cross-site"})[0] == 403
        assert request("GET", path + "?run=999")[0] == 400
        assert request("GET", f"/api/eval/jobs/{'0' * 32}/logs.zip")[0] == 404
        before = mock.upload_posts, mock.run_posts
        monkeypatch.setattr(eval_platform, "DOWNLOAD_BYTES", 32)
        code, raw, headers = request("GET", path, include_headers=True, headers={"Sec-Fetch-Site": "same-origin"})
        assert code == 200 and headers["Content-Type"] == "application/zip"
        assert headers["Content-Disposition"] == f'attachment; filename="ases-logs-{job}.zip"'
        assert headers["Cache-Control"] == "no-store" and headers["Cross-Origin-Resource-Policy"] == "same-origin"
        assert before == (mock.upload_posts, mock.run_posts)
        with zipfile.ZipFile(BytesIO(raw)) as archive:
            assert archive.testzip() is None
            manifest = json.loads(archive.read("manifest.json"))
            assert not manifest["issues"]
            assert json.loads(archive.read("report.json"))["id"] == job
            run = manifest["runs"][0]
            assert run["evaluation_id"] == snapshot["rounds"][0]["evaluation_id"]
            assert "判题完成" in archive.read(run["path"] + "run.log").decode()
            folder = run["attempts"][0]["path"]
            indexed = run["attempts"][0]["trace"]
            assert len(indexed) == 2
            for file, (_, name, body) in zip(indexed, traces):
                assert file["path"].startswith("trace/" + folder) and file["path"].endswith("-" + name)
                assert file["status"] == "ok" and file["bytes"] == len(body.encode()) > 32
                assert archive.read(file["path"]) == body.encode()
            assert json.loads(archive.read(folder + "tests.json"))
            for name in ("rounds.json", "model-io/turns.json", "model-io/turns-incremental.json"):
                body = archive.read(folder + name)
                assert b"synthetic-log-fixture" in body and len(body) > 32
            for name in ("agent_log.log", "patch.diff", "grade.json", "test_stdout.log"):
                assert any(p.startswith(folder) and p.endswith(name) for p in archive.namelist())
            assert all(_CREDENTIAL.encode() not in archive.read(p) for p in archive.namelist())


def test_portal_attempt_log_metadata_previews_download_and_partial_failure(eval_endpoint, serve_portal, monkeypatch):
    monkeypatch.setattr(eval_tasks, "_POLL", .02)
    with eval_endpoint(speed=200) as (url, mock), serve_portal(eval_platform=EvalPlatform(url)) as request:
        code, received = request("POST", "/api/batches", _portal_spec(tasks=["pro-21-01"]), authorized=True)
        assert code == 202
        ident = received["id"]
        job_path = f"/api/jobs/{ident}"
        _wait_for(lambda: request("GET", job_path)[1]["finished_at"])
        snapshot = request("GET", job_path)[1]
        round_path = f"/api/eval/jobs/{ident}/1"
        aid = snapshot["rounds"][0]["attempts"][0]["id"]
        assert type(aid) is int and snapshot["rounds"][0]["attempts"][0]["started_at"]
        attempt_path = f"{round_path}/attempts/{aid}"
        code, log = request("GET", round_path + "/log")
        assert code == 200 and "判题完成" in log["text"] and log["bytes"] == len(log["text"].encode())
        code, metadata = request("GET", attempt_path)
        assert code == 200 and metadata["issues"] == {}
        assert set(metadata["model_io"]) == {"turns.json", "turns-incremental.json"}
        assert metadata["tests"][0] == {"name": "tests/test_parser.py::test_error_position", "status": "passed", "passed": True}
        artifacts = {row["kind"]: row for row in metadata["artifacts"]}
        assert set(artifacts) == {"patch", "agent_log", "test_stdout", "grade"}
        assert all(type(row["bytes"]) is int and not row["historical"] for row in artifacts.values())
        code, trace = request("GET", attempt_path + "/trace")
        assert code == 200 and trace["source"] == "agent_log" and trace["summary"]["errors"] == 1
        assert trace["summary"]["ases"]["calls"]["main"] == trace["summary"]["turns"]
        code, terminal = request("GET", attempt_path + "/terminal")
        assert code == 200 and terminal["turns"] == trace["summary"]["turns"] and "events" not in terminal
        patch_path = attempt_path + f"/artifacts/{artifacts['patch']['id']}"
        assert request("GET", patch_path)[1]["text"].startswith("diff --git")
        for ending in ("model-io/turns.json", "model-io/turns-incremental.json", "rounds"):
            path = f"{attempt_path}/{ending}"
            code, preview = request("GET", path)
            assert code == 200 and "Authorization" in preview["text"] and "[REDACTED]" in preview["text"]
            assert "synthetic-log-fixture" not in preview["text"] and not preview["clipped"]
            code, body, headers = request("GET", path + "?download=1", include_headers=True)
            assert code == 200 and "[REDACTED]" in body and "synthetic-log-fixture" not in body
            assert headers["X-Content-Type-Options"] == "nosniff" and headers["Content-Type"] == "application/octet-stream"
            assert headers["Content-Disposition"].startswith('attachment; filename="')
            assert "X-ASES-Clipped-At-Bytes" not in headers
        assert request("GET", round_path + "/log?download=1")[0] == request("GET", patch_path + "?download=1")[0] == 200
        monkeypatch.setattr(eval_platform, "DOWNLOAD_BYTES", 32)
        code, body, headers = request("GET", patch_path + "?download=1", include_headers=True)
        assert code == 200 and len(body.encode()) == 32
        assert headers["X-ASES-Clipped-At-Bytes"] == "32"
        code, missing = request("GET", round_path + "/attempts/1/trace")
        assert code == 404 and "日志" in missing["error"]
        assert request("GET", f"{attempt_path}/model-io/%2e%2e")[0] == 400

        observe = mock._observe

        def partial(run, attempt, kind, name, query):
            if kind == "tests":
                return 503, {"detail": "暂时无法读取测试"}
            if kind == "model-io" and name is None:
                return 200, {"files": [{"filename": "turns.json"}, None, {}, {"name": "../other"}]}
            return observe(run, attempt, kind, name, query)

        monkeypatch.setattr(mock, "_observe", partial)
        code, partial_metadata = request("GET", attempt_path)
        assert code == 200 and partial_metadata["tests"] is None and set(partial_metadata["issues"]) == {"tests"}
        assert partial_metadata["artifacts"] == metadata["artifacts"] and partial_metadata["model_io"] == ["turns.json"]


def test_portal_group_and_member_routes_and_stop(eval_endpoint, serve_portal, monkeypatch):
    monkeypatch.setattr(eval_tasks, "_POLL", .02)
    with eval_endpoint(clock=lambda: 0) as (url, mock), serve_portal(eval_platform=EvalPlatform(url)) as request:
        group = "f" * 32
        spec = {"source": "eval-platform", "suite": _SUITE, "program": "ases", "model": "myai/example",
                "request_id": group, "label": "消融示例", "arms": [{"version": _VERSION, "agent_engine": "opencode"},
                {"version": "opencode-1.14.2", "agent_engine": "opencode"}]}
        assert request("POST", "/api/batches", spec, authorized=True) == (202, {"id": group})
        assert request("POST", "/api/batches", spec, authorized=True) == (202, {"id": group})
        path = f"/api/jobs/{group}"
        _wait_for(lambda: all(arm["rounds"][0]["evaluation_id"] for arm in request("GET", path)[1]["arms"]))
        code, snapshot = request("GET", path)
        assert code == 200 and snapshot["kind"] == "ablation" and snapshot["title"] == "消融示例"
        assert [row["id"] for row in request("GET", "/api/jobs")[1]["jobs"]] == [group]
        member_id = snapshot["arms"][0]["id"]
        assert request("GET", f"/api/jobs/{member_id}")[1]["group"] == group
        assert request("POST", path + "/stop")[0] == 403
        assert request("POST", path + "/stop", authorized=True)[0] == 200
        _wait_for(lambda: request("GET", path)[1]["status"] == "aborted")
        assert all(arm["status"] == "aborted" for arm in request("GET", path)[1]["arms"]) and mock.run_posts == 2


def test_model_suggestions_and_version_defaults_use_recent_runs_and_filter_by_engine():
    from ases.eval_catalog import catalog_defaults

    versions = [
        {"label": "oc-new", "id": 10, "engine": "opencode", "created_at": "2026-11-03T12:00:00Z"},
        {"label": "cc-new", "id": 11, "engine": "cc", "created_at": "2026-11-03T12:00:00Z"},
        {"label": "oc-old", "id": 1, "engine": "opencode", "created_at": "2026-11-01"},
        {"label": "cc-old", "id": 2, "engine": "claude-code", "created_at": "2026-11-01"},
    ]
    history = [
        {"model": "shared", "created_at": "2026-12-04"},
        {"id": 101, "model": "newly-used", "agent_engine": "opencode", "created_at": "2026-12-05T18:00:00+08:00",
         "version": {"id": 1, "label": "oc-old"}},
        {"model": "alpha", "agent_engine": "opencode", "created_at": "2026-12-05T01:00:00Z"},
        {"model": "anthropic", "agent_engine": "claude-code", "created_at": "2026-12-06", "version_id": 2},
        {"model": "newly-used", "agent_engine": "opencode", "created_at": "2026-12-02"},
        {"model": "unrelated", "agent_engine": "pi", "created_at": "2026-12-07"},
    ]
    defaults = catalog_defaults(versions, [*history, history[1]], ["alpha", "offline"])
    oc, cc = (defaults["models"][engine] for engine in ("opencode", "claude-code"))
    assert oc == [
        {"id": "newly-used", "run_count": 2, "last_used": "2026-12-05", "local": False},
        {"id": "alpha", "run_count": 1, "last_used": "2026-12-05", "local": True},
        {"id": "shared", "run_count": 1, "last_used": "2026-12-04", "local": False},
        {"id": "offline", "run_count": 0, "last_used": None, "local": True},
    ]
    assert [row["id"] for row in cc] == ["anthropic", "shared", "alpha", "offline"]
    assert defaults["default_versions"] == {"opencode": "oc-old", "claude-code": "cc-old"}
    assert catalog_defaults(versions, [], [])["default_versions"] == {"opencode": "oc-new", "claude-code": "cc-new"}


@pytest.mark.parametrize("engine", ["opencode", "claude-code"])
def test_version_defaults_skip_explicitly_missing_programs(engine):
    from ases.eval_catalog import catalog_defaults

    versions = [{"label": "uploaded", "file_size": 120, "file_path": "/platform/program"},
                {"label": "unknown"},
                {"label": "empty-artifacts", "artifacts": []},
                {"label": "empty-artifact", "artifact": None},
                {"label": "no-file", "file_size": None},
                {"label": "no-path", "file_path": ""},
                {"label": "zero-size", "file_size": 0}]
    versions = [{**row, "engine": engine, "id": index} for index, row in enumerate(versions, 1)]
    history = [{"version": "zero-size"}, {"version_id": 6}, {"version_id": 1}]
    catalog = catalog_defaults(versions, history, [])
    assert catalog["default_versions"] == {engine: "uploaded"}
    assert catalog_defaults(versions, history[:2], [])["default_versions"] == {engine: "unknown"}
    assert catalog_defaults(versions[2:], history, [])["default_versions"] == {}
    for row in catalog["versions"]:
        if row["label"] in {"uploaded", "unknown"}:
            assert "binary_missing" not in row
        else:
            assert row["binary_missing"] is True
        assert "file_path" not in row


def test_portal_catalog_includes_models_from_configured_profiles(eval_endpoint, serve_portal, tmp_path, portal_config_root):
    model_file = tmp_path / "demo-models.json"
    profile = {"model": "test-local-model", "base_url": "http://127.0.0.1:1/v1",
               "context_window": 32_000, "free": True}
    model_file.write_text(json.dumps({"profiles": {"local": profile}}), encoding="utf-8")
    with eval_endpoint() as (url, _), serve_portal(eval_platform=EvalPlatform(url), models_file=model_file) as request:
        catalog = request("GET", "/api/eval/catalog")[1]
        for engine in ("opencode", "claude-code"):
            assert catalog["models"][engine][0]["run_count"] > 0
            gateway = "myai/gateway-demo-model" if engine == "opencode" else "gateway-demo-model"
            assert catalog["models"][engine][-2]["id"] == gateway
            assert catalog["models"][engine][-1] == {
                "id": "test-local-model", "local": True, "run_count": 0, "last_used": None,
            }


def test_recent_runs_reads_at_most_three_pages(monkeypatch):
    from ases.eval_platform import RUNS_PAGE_SIZE

    client = EvalPlatform("http://127.0.0.1")
    pages = []

    def runs(*, page):
        pages.append(page)
        return [{"id": page * RUNS_PAGE_SIZE + index} for index in range(RUNS_PAGE_SIZE)]

    monkeypatch.setattr(client, "runs", runs)
    assert len(client.recent_runs()) == 3 * RUNS_PAGE_SIZE
    assert pages == [1, 2, 3]


def test_one_filled_upload_field_counts_as_an_uploaded_program():
    from ases.eval_catalog import catalog_defaults

    rows = [{"label": "hash-only", "engine": "opencode", "file_size": None, "file_path": None, "file_sha256": "ab12"}]
    catalog = catalog_defaults(rows, [], [])
    assert catalog["default_versions"] == {"opencode": "hash-only"}
    assert "binary_missing" not in catalog["versions"][0]
