"""Administrator-side upload and verification, with in-memory HTTP responses only."""

import base64
import hashlib
import io
import json
import os
from unittest.mock import Mock

import pytest

from scripts import eval_cli_repair as repair


@pytest.fixture
def sources(tmp_path):
    packages = []
    for ref in (11, 12):
        folder = tmp_path / str(ref)
        folder.mkdir()
        content = b"\x7fELF" + bytes([ref]) * (900_000 + ref)
        (folder / "program").write_bytes(content)
        packages.append((ref, len(content), hashlib.sha256(content).hexdigest()))
    return packages


def test_controller_roundtrip_skips_present_packages_and_never_submits(tmp_path, sources, monkeypatch):
    saved = {"ases-" + sources[1][2][:12]: []}
    blobs, writes = {}, []

    class Connection:
        def __init__(self, host, port, timeout):
            assert (host, port) == ("127.0.0.1", 8080)

        def request(self, method, path, *, body, headers):
            assert path.startswith("/api/v1/")
            route = path.removeprefix("/api/v1/").split("/")
            status = 200
            if method == "GET" and route[0] == "artifacts":
                assert route[2] == "download"
                payload = blobs[route[1]]
            elif method == "GET":
                assert route[0] == "versions" and route[2] == "artifacts"
                if route[1] not in saved:
                    status = 404
                payload = json.dumps({"items": saved.get(route[1], [])}).encode()
            else:
                assert method == "POST"
                raw = body if isinstance(body, bytes) else b"".join(body)
                assert int(headers["Content-Length"]) == len(raw)
                data = json.loads(raw)
                writes.append(route[0] if len(route) == 1 else route[2])
                if route == ["versions"]:
                    assert data["label"] not in saved
                    saved[data["label"]] = []
                else:
                    assert route[0] == "versions" and route[2] == "artifacts"
                    assert data["kind"] == "cli_package" and data["filename"] == "opencode"
                    program = base64.b64decode(data["content"], validate=True)
                    digest = hashlib.sha256(program).hexdigest()
                    assert "ases-" + digest[:12] == route[1] and saved[route[1]] == []
                    ident = len(blobs) + 1
                    blobs[str(ident)] = program
                    saved[route[1]].append({"id": ident, "kind": "cli_package", "bytes": len(program),
                                            "sha256": digest, "download": "https://other.invalid"})
                payload = b"{}"
            self.response = io.BytesIO(payload)
            self.response.status = status

        def getresponse(self):
            return self.response

        def close(self):
            pass

    monkeypatch.setattr(repair.http.client, "HTTPConnection", Connection)
    client = repair.Backend("")
    assert repair.repair(client, tmp_path, sources) == 2 and not writes
    if os.name == "posix":
        from ases import eval_controller

        endpoint = "https://web.example.invalid/eval"
        monkeypatch.setenv("ASES_EVAL_REPAIR_URL", endpoint)
        monkeypatch.setenv("ASES_EVAL_REPAIR_SSH", "controller")
        monkeypatch.setattr(repair, "_connection", lambda root: (client, tmp_path))
        (tmp_path / "data-dir").touch()

        def ssh(command, **options):
            response = repair.controller(tmp_path, io.BytesIO(options["input"]))
            return Mock(returncode=0, stdout=json.dumps(response).encode())

        monkeypatch.setattr(eval_controller.subprocess, "run", ssh)
        assert eval_controller.verify(endpoint, sources) == ["repaired", "repaired"]
        assert eval_controller.verify(endpoint, sources) == ["verified", "verified"]
    else:
        assert repair.repair(client, tmp_path, sources, apply=True) == 0
    assert repair.repair(client, tmp_path, sources, apply=True) == 0
    assert writes == ["versions", "artifacts", "artifacts"]
    blobs["1"] = b"x" + blobs["1"][1:]
    with pytest.raises(ValueError, match="下载文件"):
        repair.repair(client, tmp_path, sources, apply=True)
    assert len(writes) == 3


@pytest.mark.parametrize("fault", ["source", "digest", "duplicate", "missing_id", "unknown", "permissions"])
def test_both_files_and_existing_artifacts_are_checked_before_any_write(tmp_path, sources, monkeypatch, fault):
    if fault == "source":
        (tmp_path / "12/program").write_bytes(b"wrong")
    item = {"id": 9, "kind": "cli_package"}
    second = {"digest": [{**item, "sha256": "0" * 64}], "duplicate": [item, item],
              "missing_id": [{"kind": "cli_package"}], "unknown": {"unknown": 42}}.get(fault, [])
    conn = Mock()
    responses = [io.BytesIO(b"[]"), io.BytesIO(json.dumps(second).encode())]
    responses[0].status = 200
    responses[1].status = 403 if fault == "permissions" else 200
    conn.getresponse.side_effect = responses
    monkeypatch.setattr(repair.http.client, "HTTPConnection", Mock(return_value=conn))
    with pytest.raises(ValueError):
        repair.repair(repair.Backend(""), tmp_path, sources, apply=True)
    assert all(call.args[0] == "GET" for call in conn.request.call_args_list)
