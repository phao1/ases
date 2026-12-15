import errno
import http.client
import json
import shutil
import threading
import time
from contextlib import contextmanager
from urllib.parse import urlencode

import pytest

from ases import config, platform, portal
from ases import portal_options
from ases.agents.kernels import KernelSelection
from ases.compare import CompareRuntime
from ases.compare import engine as compare_engine
from ases.gateway import proxy
from ases.gateway.client import FakeClient
from ases.models import select_profile

from test_compare import TEST_TOKEN, action, repo, upstream


@pytest.fixture
def portal_config_root(tmp_path, monkeypatch):
    root = tmp_path / "portal-repo"
    for name in ("bench/suites.json", "docs/portal/glossary.json", "docs/portal/index.html"):
        destination = root / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(config.REPO_ROOT / name, destination)
    monkeypatch.setattr(config, "REPO_ROOT", root)
    return root


@pytest.fixture
def serve_portal(loopback_http, monkeypatch, tmp_path):
    if proxy.ThreadingHTTPServer is not portal.ThreadingHTTPServer:
        class InProcessPortal(proxy.ThreadingHTTPServer):
            def server_close(self):
                self.jobs.close()
                super().server_close()

        monkeypatch.setattr(portal, "PortalServer", InProcessPortal)

    @contextmanager
    def serve(runtime=None, **kwargs):
        with portal.make_server(port=0, jobs_dir=tmp_path / "jobs", runtime=runtime or CompareRuntime(),
                                **kwargs) as server:
            assert server.server_address[0] == "127.0.0.1"
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .01})
            thread.start()

            def request(method, path, data=None, *, authorized=False, headers=None, include_headers=False):
                headers = dict(headers or {})
                if isinstance(data, dict):
                    data = json.dumps(data)
                    headers.setdefault("Content-Type", "application/json")
                if authorized:
                    headers["X-ASES-Portal"] = "1"
                conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
                try:
                    conn.request(method, path, body=data, headers=headers)
                    response = conn.getresponse()
                    mime = response.getheader("Content-Type", "")
                    raw = response.read()
                    if not mime.startswith("application/zip"):
                        raw = raw.decode()
                    if mime.startswith("application/json"):
                        raw = json.loads(raw)
                    return (response.status, raw, response.headers) if include_headers else (response.status, raw)
                finally:
                    conn.close()

            try:
                yield request
            finally:
                server.shutdown()
                thread.join()

    return serve


def test_live_mode_static_placeholder_and_api_validation(serve_portal, repo):
    with pytest.raises(ValueError, match="loopback"):
        portal.make_server("0.0.0.0", 0)
    static = (config.REPO_ROOT / "docs/portal/index.html").read_text(encoding="utf-8")
    assert 'data-portal-mode="static"' in static and "当前打开的是离线文件" in static
    assert 'id="technique-showcase"' in static
    with serve_portal() as request:
        status, live = request("GET", "/")
        assert status == 200 and live == static.replace('data-portal-mode="static"', 'data-portal-mode="live"', 1)
        assert 'id="launch-form"' in live and "mountLaunch" in live
        assert request("GET", "/api/jobs", headers={"Host": "untrusted.example"})[0] == 403
        fields = {"repo": str(repo), "mode": "qa", "groups": "C,B0"}
        status, estimate = request("GET", "/api/estimate?" + urlencode(fields))
        assert status == 200 and estimate["repo_tokens"] > 0 and estimate["max_usd"] == 3
        assert str(repo) not in json.dumps(estimate)

        data = {**fields, "prompt": "What is VALUE?", "confirm_cost": True, "budget_usd": 4}
        assert request("POST", "/api/jobs", data)[0] == 403
        status, error = request("POST", "/api/jobs", data, authorized=True)
        assert status == 400 and "maximum" in error["error"]
        assert request("POST", "/api/jobs", {}, authorized=True, headers={"Origin": "https://untrusted.example"})[0] == 403
        assert request("POST", "/api/jobs", b"a" * 65_537, authorized=True)[0] == 413
        assert request("POST", "/api/jobs", b"{}", authorized=True)[0] == 415
        assert request("POST", "/api/jobs", {**data, "budget_usd": 1, "confirm_cost": False}, authorized=True)[0] == 400
        assert request("GET", "/api/jobs")[1]["jobs"] == []


def test_portal_options_survive_missing_kernel_labels_and_unavailable_probes(serve_portal, monkeypatch):
    class Options(portal_options.PortalOptions):
        def __init__(self, *args):
            super().__init__(*args)
            self.glossary["kernels"].pop("opencode", None)

    def probe(name):
        if name == "opencode":
            raise PermissionError("fixture cannot create a symlink")
        return KernelSelection(name, "1.2.3")

    monkeypatch.setattr(portal, "PortalOptions", Options)
    monkeypatch.setattr(portal_options, "resolve_kernel", probe)
    with serve_portal() as request:
        status, options = request("GET", "/api/options")
        assert status == 200
        kernels = {kernel["name"]: kernel for kernel in options["kernels"]}
        assert kernels["opencode"]["label"] == "opencode"
        assert not kernels["opencode"]["available"] and kernels["dsh"]["available"]


def test_new_jobs_report_missing_model_key_before_queueing(serve_portal, repo):
    compare = {"repo": str(repo), "prompt": "What is VALUE?", "confirm_cost": True}
    batch = {"suite": "s0", "budget_usd": 1, "confirm_cost": True}
    with serve_portal(CompareRuntime()) as request:
        for route, data in (("/api/jobs", compare), ("/api/batches", batch)):
            status, error = request("POST", route, {**data, "model_profile": "deepseek-flash"}, authorized=True)
            assert status == 400 and error["field"] == "model_profile"
            assert "DEEPSEEK_API_KEY" in error["error"] and "本地 Profile" in error["error"]
        assert request("GET", "/api/jobs")[1]["jobs"] == []


def test_submit_reports_a_task_file_sharing_violation(serve_portal, repo, monkeypatch):
    def locked(*args, **kwargs):
        error = PermissionError(errno.EACCES, "fixture file lock", "/private/job.json")
        error.winerror = 32
        raise error

    monkeypatch.setattr(portal, "ComparisonJob", locked)
    data = {"repo": str(repo), "prompt": "What is VALUE?", "confirm_cost": True}
    with serve_portal(CompareRuntime(api_key=TEST_TOKEN)) as request:
        status, error = request("POST", "/api/jobs", data, authorized=True)
        assert status == 500
        assert "WinError 32" in error["error"] and "文件正被其他程序占用" in error["error"]
        assert "/private" not in error["error"]


def test_job_metadata_is_replaced_after_the_writer_closes(tmp_path, monkeypatch):
    handles = []
    temp_file, replace_file = platform.NamedTemporaryFile, platform.os.replace

    def tracked(*args, **kwargs):
        handle = temp_file(*args, **kwargs)
        handles.append(handle)
        return handle

    def windows_replace(source, target):
        assert handles[-1].closed, "Windows can deny replacing an open source file"
        replace_file(source, target)

    monkeypatch.setattr(platform, "NamedTemporaryFile", tracked)
    monkeypatch.setattr(platform.os, "replace", windows_replace)
    path = tmp_path / "job.json"
    compare_engine._write(path, "first")
    compare_engine._write(path, "updated")
    assert path.read_text() == "updated"
    assert list(tmp_path.iterdir()) == [path]


def test_portal_discovers_and_updates_local_gateway_profiles(serve_portal, portal_config_root, repo, monkeypatch):
    local = portal_config_root / "models.local.json"
    old_address = "http://127.0.0.1:6000/v1"
    profile = {"base_url": old_address, "model": "before", "context_window": 24_000, "free": True}
    local.write_text(json.dumps({"default": "old", "profiles": {"old": profile, "peer": {**profile, "model": "peer"}}}),
                     encoding="utf-8-sig")
    discovered = []

    def upstream(address, profile):
        def get(method, path, body, headers):
            assert (method, path, body, headers) == ("GET", "/v1/models", None, {})
            discovered.append(address)
            return 200, [], b'{"data":[{"id":"after","context_window":64000}]}'
        return get

    monkeypatch.setattr(portal_options, "_url_upstream", upstream)
    with serve_portal(CompareRuntime.from_env(select_profile(local)), models_file=local) as request:
        status, details = request("GET", "/api/models/edit?model_profile=old&model_config=default")
        assert status == 200 and details["base_url"] == old_address and not details["api_key_env"]
        address = {"base_url": "http://127.0.0.1:8787", "api_key_env": ""}
        status, options = request("POST", "/api/models/discover", address, authorized=True)
        assert status == 200 and options["models"] == [{"id": "after", "context_window": 64_000}]
        assert discovered == ["http://127.0.0.1:8787/v1"]
        fields = {**address, "name": "old", "model": "after", "context_window": 64_000, "stream_only": True,
                  "update_shared": True}
        assert request("POST", "/api/models/configure", fields)[0] == 403
        status, response = request("POST", "/api/models/configure", fields, authorized=True)
        assert status == 200 and response == {"model_config": "default", "model_profile": "old"}
        saved = json.loads(local.read_text())["profiles"]
        assert saved["old"]["stream_only"] and saved["old"]["model"] == "after" and saved["old"]["free"]
        assert saved["old"]["base_url"] == saved["peer"]["base_url"] == discovered[0]
        query = urlencode({"repo": str(repo), "small_window": 8_000, "groups": "C", "model_profile": "old"})
        status, estimate = request("GET", "/api/estimate?" + query)
        assert status == 200 and estimate["model"] == "after"
        assert request("POST", "/api/models/configure",
                       {**fields, "base_url": "http://user:secret@invalid.test"}, authorized=True)[0] == 400
        assert json.loads(local.read_text())["profiles"] == saved

        bulk = {**address, "stream_only": True, "models": [
            {"id": "after", "context_window": 96_000},
            {"id": "provider/vision", "context_window": 192_000, "modalities": ["text", "image"]},
            {"id": "fallback", "context_window": None},
        ]}
        assert request("POST", "/api/models/configure", bulk, authorized=True)[0] == 400
        assert json.loads(local.read_text())["profiles"] == saved
        status, imported = request("POST", "/api/models/configure", {**bulk, "context_window": 32_000}, authorized=True)
        assert status == 200 and imported == {"model_config": "default", "model_profile": "old", "imported": 3}
        options = request("GET", "/api/options")[1]
        profiles = {item["name"]: item for item in options["model_profiles"]}
        assert profiles["old"]["window"] == 96_000 and profiles["old"]["free"]
        assert profiles["fallback"]["window"] == 32_000 and profiles["fallback"]["stream_only"]
        vision = next(item for name, item in profiles.items() if name.startswith("provider-vision-"))
        assert vision["window"] == 192_000 and vision["modalities"] == ["text", "image"]


def test_portal_uses_default_kernel_for_queued_jobs(serve_portal, upstream, repo, fake_pi, local_workspace, monkeypatch):
    opencode = fake_pi('''
        import json
        import sys

        if sys.argv[1:] == ["--version"]:
            print("1.19.6")
        else:
            assert "What is VALUE?" in sys.stdin.read()
            print(json.dumps({"type": "text", "part": {"text": "1"}}))
    ''', "opencode")
    monkeypatch.setenv("ASES_OPENCODE_BIN", str(opencode))
    with upstream(FakeClient([action("answer", value="1")])) as port:
        runtime = CompareRuntime(TEST_TOKEN, f"http://127.0.0.1:{port}/v1", kernel="opencode", isolation="none")
        with serve_portal(runtime) as request:
            status, queued = request("POST", "/api/jobs", {
                "repo": str(repo), "mode": "qa", "groups": "C,B", "prompt": "What is VALUE?", "confirm_cost": True,
                "small_window": 10_000, "big_window": 20_000,
            }, authorized=True)
            assert status == 202, queued
            root = f"/api/jobs/{queued['id']}"
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                _, job = request("GET", root)
                if job["status"] == "completed":
                    break
                threading.Event().wait(.02)
            assert job["status"] == "completed", job
            assert job["spec"]["kernel"] == "opencode" and job["spec"]["kernel_version"] == "1.19.6"
            status, report = request("GET", root + "/report")
            assert status == 200 and [run["answer"] for run in report["groups"]] == ["1", "1"]


def test_api_lanes_report_elapsed_group_wall_time(serve_portal, tmp_path, monkeypatch):
    job_id = "1" * 32
    path = tmp_path / "jobs" / job_id
    path.mkdir(parents=True)
    groups = {
        group: {"status": state, "window": 30_000, "run_id": f"{group}-{job_id}-r0",
                "started_at": started, "finished_at": finished}
        for group, state, started, finished in (
            ("C", "completed", 100.0, 104.75), ("B", "running", 114.5, None),
            ("A", "queued", None, None), ("C1", "cancelled", None, 119.0),
        )
    }
    (path / "job.json").write_text(json.dumps({
        "id": job_id, "status": "running", "groups": groups, "spec": {"small_window": 30_000, "big_window": 40_000},
    }), encoding="utf-8", newline="\n")
    (path / "events.jsonl").touch()
    (path / "ledger.jsonl").touch()

    monkeypatch.setattr(portal, "time", lambda: 120.0)
    with serve_portal() as request:
        status, job = request("GET", f"/api/jobs/{job_id}")
        assert status == 200
        assert {lane["group"]: lane["seconds"] for lane in job["lanes"]} == {"C": 4.75, "B": 5.5, "A": 0.0, "C1": 0.0}
        monkeypatch.setattr(portal, "time", lambda: 122.0)
        status, job = request("GET", f"/api/jobs/{job_id}")
        assert status == 200
        assert [lane["seconds"] for lane in job["lanes"]][:2] == [4.75, 7.5]


def test_api_history_progress_cancel_queue_and_reports(serve_portal, repo, upstream):
    entered, release = threading.Event(), threading.Event()
    private_path = "/home/portal-example/a-repo/private.py"
    env_path = str(repo / ".env")

    def answer(messages):
        entered.set()
        assert release.wait(4)
        return action("answer", value=f"VALUE is 1. {TEST_TOKEN} {private_path} {env_path}")

    fake = FakeClient(responder=answer)
    received = []
    with upstream(fake) as port, serve_portal(CompareRuntime(TEST_TOKEN, f"http://127.0.0.1:{port}/v1")) as request:
        def get(path):
            status, value = request("GET", path)
            assert status == 200, value
            received.append(value)
            return value

        def post(path, data):
            status, value = request("POST", path, data, authorized=True)
            assert status in (200, 202), value
            received.append(value)
            return value

        data = {"repo": str(repo), "prompt": f"What is VALUE in {repo}/amount.py?", "mode": "qa",
                "groups": ["C"], "budget_usd": 1, "confirm_cost": True}
        try:
            first = post("/api/jobs", data)["id"]
            assert entered.wait(3)
            active = get(f"/api/jobs/{first}")
            assert active["status"] == "running" and active["lanes"][0]["status"] == "running"
            assert {event["type"] for event in active["events"]} == {"started", "activity"}
            second = post("/api/jobs", data)["id"]
            assert get(f"/api/jobs/{second}")["status"] == "queued"
            assert request("POST", f"/api/jobs/{second}/cancel", {})[0] == 403
            assert post(f"/api/jobs/{second}/cancel", {})["status"] == "cancelled"
            assert get(f"/api/jobs/{second}/report")["status"] == "cancelled"
        finally:
            release.set()

        deadline = time.monotonic() + 5
        while (status := get(f"/api/jobs/{first}"))["status"] != "completed" and time.monotonic() < deadline:
            time.sleep(.02)
        assert status["status"] == "completed", status
        assert status["ledger"]["cost_usd"] > 0 and status["ledger"]["calls"] == 1
        assert {event["type"] for event in status["events"]} == {"started", "activity", "call", "finished"}
        report = get(status["report"])
        assert report["groups"][0]["answer"].startswith("VALUE is 1.")
        assert report["groups"][0]["chart"] and report["groups"][0]["success"] is None
        assert "# 仓库任务对比" in get(status["report_md"])
        history = get("/api/jobs")["jobs"]
        assert {item["id"]: item["status"] for item in history} == {first: "completed", second: "cancelled"}
        assert len(fake.calls) == 1

    encoded = json.dumps(received)
    for private in (TEST_TOKEN, private_path, env_path, str(repo), "/home/", ".env"):
        assert private not in encoded
