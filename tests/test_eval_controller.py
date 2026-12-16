"""The SSH boundary carries only Web IDs, byte counts and digests."""

import hashlib
import io
import json
import os
import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest

from ases import cli, eval_controller
from ases.eval_platform import EvalPlatformError
from scripts import eval_cli_repair as repair

URL = "https://example.invalid/eval"
MANIFEST = [(443, 123, "a" * 64), (444, 124, "b" * 64)]


@pytest.fixture
def ssh(monkeypatch):
    monkeypatch.setenv("ASES_EVAL_REPAIR_URL", URL)
    monkeypatch.setenv("ASES_EVAL_REPAIR_SSH", "test-controller")
    run = Mock()
    monkeypatch.setattr(eval_controller.subprocess, "run", run)
    return run


def test_ssh_sends_only_the_exact_manifest_and_checks_configuration(ssh, capsys):
    def respond(cmd, **kwargs):
        assert cmd[0] == "ssh" and cmd[-2] == "test-controller"
        assert "-oStrictHostKeyChecking=yes" in cmd and "-oBatchMode=yes" in cmd and "-oForwardAgent=no" in cmd
        assert kwargs["stderr"] == subprocess.DEVNULL and 0 < kwargs["timeout"] <= 600
        assert not kwargs.get("shell") and not any("a" * 64 in arg for arg in cmd)
        assert kwargs["input"] == json.dumps({"packages": MANIFEST if ssh.call_count == 2 else []},
                                             separators=(",", ":")).encode()
        packages = json.loads(kwargs["input"])["packages"]
        result = {"verified": packages, "status": ["verified", "repaired"] if packages else []}
        return subprocess.CompletedProcess(cmd, 0, json.dumps(result).encode())

    ssh.side_effect = respond
    assert cli.main(["eval", "check-controller"]) == 0
    assert "检查通过" in capsys.readouterr().out
    assert eval_controller.verify(URL, MANIFEST) == ["verified", "repaired"]


@pytest.mark.parametrize("case", ["foreign", "ssh_option", "incomplete", "duplicate", "digest", "zero", "bool"])
def test_config_and_manifest_are_closed_to_ambient_requests(ssh, monkeypatch, case):
    if case == "ssh_option":
        monkeypatch.setenv("ASES_EVAL_REPAIR_SSH", "-oProxyCommand=test")
    if case == "incomplete":
        monkeypatch.delenv("ASES_EVAL_REPAIR_URL")
    rows = {"duplicate": MANIFEST * 2, "digest": [(1, 3, "../file")], "bool": [(True, 3, "f" * 64)],
            "zero": [(0, 10, "f" * 64)]}.get(case, MANIFEST)
    with pytest.raises(EvalPlatformError):
        eval_controller.verify(URL + "/another" if case == "foreign" else URL, rows)
    ssh.assert_not_called()


@pytest.mark.parametrize("case", ["forged", "partial", "reordered", "exit", "noise", "timeout", "ssh", "os", "unknown"])
def test_bad_receipts_block_runs_without_reflecting_remote_text(ssh, case):
    receipt = {"verified": MANIFEST, "status": ["verified", "repaired"]}
    if case == "forged":
        receipt["verified"] = [(443, 123, "f" * 64), MANIFEST[1]]
    if case == "partial":
        receipt["status"] = ["verified"]
    if case == "reordered":
        receipt["verified"] = MANIFEST[::-1]
    if case == "unknown":
        receipt["error"] = "sensitive"
        receipt["status"] = ["unknown", "verified"]
    out = b"sensitive" if case == "noise" else json.dumps(receipt).encode()
    ssh.return_value = subprocess.CompletedProcess([], {"exit": 1, "ssh": 255}.get(case, 0), out)
    if case in ("timeout", "os"):
        ssh.side_effect = subprocess.TimeoutExpired("sensitive", 25) if case == "timeout" else OSError("sensitive")
    with pytest.raises(EvalPlatformError) as exc:
        eval_controller.verify(URL, MANIFEST)
    assert exc.value.status == 422 and "sensitive" not in str(exc.value) and ssh.call_count == 1


@pytest.mark.parametrize("request_body", [
    b"x" * 1025, b"[]", b'{"packages":[],"path":"somewhere"}', b'{"packages":[[1]]}',
    json.dumps({"packages": [[False, 10, "f" * 64]]}).encode(),
    json.dumps({"packages": [MANIFEST[0]] * 2}).encode(),
    json.dumps({"packages": [[1, 10, "../file"]]}).encode(),
])
def test_controller_rejects_untrusted_input_before_any_io(request_body, monkeypatch, tmp_path):
    connect = Mock()
    monkeypatch.setattr(repair, "_connection", connect)
    assert repair.controller(tmp_path, io.BytesIO(request_body)) == {"error": "setup"}
    connect.assert_not_called()


@pytest.mark.skipif(os.name != "posix", reason="controller runs on Linux")
def test_install_probe_and_download_with_private_files_only(monkeypatch, tmp_path):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(repair.sys, "stdin", Mock(isatty=lambda: True))
    monkeypatch.setattr(repair.getpass, "getpass", lambda prompt: "fixture")
    data = tmp_path / "data"
    folder = data / "443"
    folder.mkdir(parents=True)
    content = b"\x7fELF" + b"sample"
    digest = hashlib.sha256(content).hexdigest()
    (folder / "cli").write_bytes(content)
    assert repair.install(data, True) == 0
    root = tmp_path / ".local/share/ases-eval"
    assert (root / "eval_cli_repair.py").read_bytes() == Path(repair.__file__).read_bytes()
    key = root / "api-key"
    assert key.stat().st_mode & 0o077 == 0
    stub = Mock()
    monkeypatch.setattr(repair, "Backend", lambda _: stub)
    check = b'{"packages":[]}'
    assert repair.controller(root, io.BytesIO(check)) == {"verified": [], "status": []}
    stub.request.assert_not_called()
    key.chmod(0o644)
    assert repair.controller(root, io.BytesIO(check)) == {"error": "setup"}
    key.chmod(0o600)
    rows = [[443, len(content), digest]]
    request = json.dumps({"packages": rows}).encode()
    stub.request.side_effect = [[{"kind": "cli_package", "id": 1}], None]
    assert repair.controller(root, io.BytesIO(request)) == {"verified": rows, "status": ["verified"]}
    stub.request.assert_called_with("artifacts/1/download", download=(len(content), digest))
    (folder / "cli").write_bytes(b"corrupt")
    assert repair.controller(root, io.BytesIO(request)) == {"error": "file"}
    assert stub.request.call_count == 2
