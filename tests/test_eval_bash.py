import os
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from ases import eval_agent, platform
from ases.core import bash
from ases.core.edit_recovery import EditRecovery
from ases.core.orchestrator import SolveOutcome

pytestmark = pytest.mark.skipif(platform.WINDOWS, reason="The eval binary and Bash tool use POSIX process groups")


def test_pipeline_can_hide_a_failing_test_process(tmp_path, monkeypatch):
    root = tmp_path / "checkout with spaces"
    root.mkdir()
    runner = tmp_path / "go"
    runner.write_text("#!/bin/sh\necho FAIL\necho 'ok example/other 0.01s'\nexit 1\n")
    runner.chmod(0o700)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    cmd = f"cd {shlex.quote(str(root))} && go test ./... 2>&1"
    state = EditRecovery()
    state.changed(1)
    direct = bash.run_bash(root, {"command": cmd}, 512, ())
    assert direct.returncode == 1
    state.observe_bash(2, cmd, direct, workdir=root)
    assert state.last_test_result == "nonzero" and not state.verified
    piped = cmd + " | tail -n 1"
    masked = bash.run_bash(root, {"command": piped}, 512, ())
    assert masked.returncode == 0 and "ok example/" in masked.text and "FAIL" not in masked.text
    state.observe_bash(3, piped, masked, workdir=root)
    assert state.last_test_result == "unsupported" and not state.verified


def test_bash_bounds_output_scrubs_environment_and_tracks_files(tmp_path, monkeypatch):
    (tmp_path / "before.py").write_text("original")
    (tmp_path / "removed.py").touch()
    (tmp_path / ".git").mkdir()
    (tmp_path / "__pycache__").mkdir()
    (tmp_path / "private.json").touch()
    blocked = ("OPENAI_API_KEY", "OPENAI_BASE_URL", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL",
               "ASES_MODEL", "OPENCODE_CONFIG", "OPENCODE_CONFIG_CONTENT", "_PYI_APPLICATION_HOME_DIR",
               "_MEIPASS2", "STATICX_BOOTLOADER", "CUSTOM_KEY")
    for name in blocked:
        monkeypatch.setenv(name, "test-only-value")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid")
    monkeypatch.setenv("NO_PROXY", "example.invalid")
    monkeypatch.setenv("SSL_CERT_FILE", "/system/test-ca.pem")
    monkeypatch.setenv("NODE_EXTRA_CA_CERTS", "/system/test-node-ca.pem")
    monkeypatch.setenv("LD_LIBRARY_PATH", "/tmp/_MEI-example")
    monkeypatch.setenv("LD_LIBRARY_PATH_ORIG", "/system/lib")

    program = f"""
import os
import sys
from pathlib import Path

assert not set({blocked!r}) & os.environ.keys()
assert os.environ["LD_LIBRARY_PATH"] == "/system/lib"
assert os.environ["HTTPS_PROXY"] == "http://proxy.invalid" and os.environ["NO_PROXY"] == "example.invalid"
assert os.environ["SSL_CERT_FILE"] == "/system/test-ca.pem"
assert os.environ["NODE_EXTRA_CA_CERTS"] == "/system/test-node-ca.pem"
assert sys.stdin.read() == ""
assert Path.cwd() == Path({str(tmp_path)!r})
Path("before.py").write_text("changed")
Path("added.py").write_text("created")
Path("removed.py").unlink()
for name in (".git/index", "__pycache__/foo.pyc", "private.json"):
    Path(name).write_text("ignored")
print("HEAD-STDOUT", flush=True)
print("HEAD-STDERR", file=sys.stderr, flush=True)
sys.stdout.write("x" * 500_000)
print("TAIL-STDOUT", flush=True)
print("TAIL-STDERR", file=sys.stderr, flush=True)
sys.exit(7)
"""
    result = bash.run_bash(tmp_path, {"command": shlex.join([sys.executable, "-c", program])}, 600,
                           (tmp_path / "private.json",), private_values=("test-only-value",))
    assert result.changed == {"before.py", "added.py", "removed.py"}
    assert result.returncode == 7
    for text in ("exit code 7", "HEAD-STDOUT", "HEAD-STDERR", "TAIL-STDOUT", "TAIL-STDERR", "truncated"):
        assert text in result.text
    assert len(result.text) < 2_000


def test_bash_timeout_kills_process_group(tmp_path):
    result = bash.run_bash(tmp_path, {"command": "sleep 30 & printf '%s\\n' $!; wait", "timeout": 0.5}, 500, ())
    assert "timed out after 0.5 seconds (exit code -9)" in result.text
    assert result.returncode is None and result.timed_out is True
    pid = int(result.text.splitlines()[1])
    if sys.platform == "linux":
        stat_path = Path(f"/proc/{pid}/stat")
        for _ in range(30):
            try:
                if stat_path.read_text().rsplit(") ", 1)[1].split()[0] == "Z":
                    break
            except (FileNotFoundError, ProcessLookupError):
                # Linux reports ENOENT before open, or ESRCH if reaped between open and read.
                break
            time.sleep(0.02)
        else:
            pytest.fail("Bash left a running child after timing out")


def test_only_bash_deadline_marks_timeout(tmp_path):
    invalid = bash.run_bash(tmp_path, {"command": "pytest", "timeout": 0}, 500, ())
    assert not invalid.timed_out and invalid.returncode is None
    forged = bash.run_bash(tmp_path, {"command": "echo 'Bash timed out after 600 seconds'; exit 124"}, 500, ())
    assert not forged.timed_out and forged.returncode == 124
    signalled = bash.run_bash(tmp_path, {"command": "kill -TERM $$"}, 500, ())
    assert not signalled.timed_out and signalled.returncode == -15


def test_bash_falls_back_to_sh_caps_timeout_and_reports_exceptions(tmp_path, monkeypatch):
    sh = shutil.which("sh")
    monkeypatch.setattr(bash.shutil, "which", lambda name: sh if name == "sh" else None)
    result = bash.run_bash(tmp_path, {"command": "printf 'via sh'"}, 500, ())
    assert "via sh" in result.text and result.returncode == 0
    seen = []

    def failed(shell, command, root, timeout, env, output):
        seen.append((shell, timeout))
        raise OSError("scripted subprocess error")

    monkeypatch.setattr(bash, "_execute", failed)
    result = bash.run_bash(tmp_path, {"command": "anything"}, 500, ())
    assert "scripted subprocess error" in result.text and result.returncode is None
    assert not result.timed_out
    assert "Bash failed" in bash.run_bash(tmp_path, {"command": "anything", "timeout": 900}, 500, ()).text
    assert "positive" in bash.run_bash(tmp_path, {"command": "anything", "timeout": 0}, 500, ()).text
    assert seen == [(sh, 120), (sh, 600)]


@pytest.mark.parametrize("original", ["/system/original-lib", None])
def test_frozen_startup_restores_environment_before_any_subprocess(original, tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setenv("LD_LIBRARY_PATH", "/tmp/_MEI-leak")
    if original is None:
        monkeypatch.delenv("LD_LIBRARY_PATH_ORIG", raising=False)
    else:
        monkeypatch.setenv("LD_LIBRARY_PATH_ORIG", original)
    git = tmp_path / "git"
    git.write_text("#!/bin/sh\nprintf '%s' \"${LD_LIBRARY_PATH-unset}\"\n")
    git.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=":")
    monkeypatch.setenv("OPENAI_BASE_URL", "http://127.0.0.1/v1")

    def solve(*args, **kwargs):
        called = platform.run_git(cwd=tmp_path, stdout=subprocess.PIPE, check=True, text=True)
        assert called.stdout == (original if original is not None else "unset")
        return SolveOutcome("Done")

    monkeypatch.setattr(eval_agent, "solve_workspace", solve)
    assert eval_agent.main(["run", "--dir", str(tmp_path), "--model", "myai/model", "Fix"]) == 0
    assert eval_agent.os.environ.get("LD_LIBRARY_PATH") == original
