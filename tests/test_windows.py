import errno
import io
import json
import os
import stat
import subprocess
import sys
import time
from contextlib import contextmanager
from threading import Event
from types import SimpleNamespace

import pytest

from ases import cli, config, platform
from ases.agents import kernels, pi, windows
from ases.agents.isolation import resolve_isolation
from ases.bench._patches import patched_files
from ases.compare.artifacts import _pipe_reader
from ases.core.orchestrator import _apply_replace
from ases.knowledge import resolve
from ases.repository import repo_path


def test_file_lock_excludes_other_writers_without_blocking_artifact_readers(tmp_path):
    path = tmp_path / "results.jsonl"
    data = b'{"ready":true}\n'
    path.write_bytes(data)
    lock_path = path.with_suffix(".jsonl.lock") if platform.WINDOWS else path
    with platform.open_locked(path, "a+b"):
        with path.open("rb") as reader:
            assert reader.read() == data
        with lock_path.open("a+b") as lock:
            with pytest.raises(BlockingIOError):
                platform.lock_file(lock, blocking=False)
    with platform.open_locked(path, "rb", shared=True) as reader:
        assert reader.read() == data


@pytest.mark.parametrize("blocking", [False, True])
def test_windows_lock_retries_contention_and_preserves_position(monkeypatch, tmp_path, blocking):
    monkeypatch.setattr(platform, "WINDOWS", True)
    pauses, offsets = [], []

    def locking(fd, mode, size):
        assert (mode, size) == (2, 1)
        offsets.append(os.lseek(fd, 0, os.SEEK_CUR))
        if len(offsets) == 1:
            raise OSError(errno.EACCES, "locked")

    monkeypatch.setitem(sys.modules, "msvcrt", SimpleNamespace(locking=locking, LK_NBLCK=2))
    monkeypatch.setattr(platform.time, "sleep", pauses.append)
    path = tmp_path / "ledger.jsonl.lock"
    path.write_bytes(b"line\n")
    with path.open("r+b", buffering=0) as file:
        file.seek(2)
        if blocking:
            platform.lock_file(file)
        else:
            with pytest.raises(BlockingIOError):
                platform.lock_file(file, blocking=False)
        assert file.tell() == 2
    assert offsets == [0] * (2 if blocking else 1)
    assert len(pauses) == int(blocking) and path.read_bytes() == b"line\n"


def test_windows_atomic_replace_retries_sharing_violation(monkeypatch, tmp_path):
    monkeypatch.setattr(platform, "WINDOWS", True)
    source, target = tmp_path / "source", tmp_path / "target"
    source.write_bytes(b"new")
    target.write_bytes(b"old")
    replace = os.replace
    calls = []

    def busy_once(*args):
        calls.append(args)
        if len(calls) == 1:
            error = PermissionError("file is open")
            error.winerror = 32
            raise error
        replace(*args)

    monkeypatch.setattr(os, "replace", busy_once)
    platform.atomic_replace(source, target)
    assert len(calls) == 2 and target.read_bytes() == b"new" and not source.exists()


def test_rmtree_removes_readonly_git_objects(tmp_path):
    tree = tmp_path / "checkout"
    obj = tree / ".git/objects/ab/object"
    obj.parent.mkdir(parents=True)
    obj.touch()
    obj.chmod(stat.S_IREAD)
    platform.rmtree(tree)
    assert not tree.exists()


def test_timeout_terminates_a_descendant_holding_the_output_pipe(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    child = "from pathlib import Path; Path('ready').touch(); import threading; threading.Event().wait(60)"
    parent = (
        "import subprocess, sys, threading\n"
        f"subprocess.Popen([sys.executable, '-c', {child!r}], stdout=sys.stdout)\n"
        "print('started', flush=True)\n"
        "threading.Event().wait(60)\n"
    )
    with platform.process_tree([sys.executable, "-c", parent], cwd=tmp_path, env=platform.windows_environment(home),
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE) as (process, kill):
        try:
            deadline = time.monotonic() + 10
            while not (tmp_path / "ready").exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert (tmp_path / "ready").exists()
            with pytest.raises(subprocess.TimeoutExpired):
                process.communicate(timeout=0.01)
        finally:
            kill()
        # A surviving descendant would keep stdout open and prevent communicate from reaching EOF.
        stdout, stderr = process.communicate(timeout=3)
        assert stdout.splitlines() == [b"started"] and not stderr
        assert process.returncode == platform.KILLED_EXIT_CODE


def test_windows_process_polling_kills_on_cancellation(monkeypatch):
    monkeypatch.setattr(platform, "WINDOWS", True)
    stopped = Event()
    killed = Event()
    command = ["fixture.exe"]

    def communicate(*, timeout=None):
        if timeout is None:
            assert killed.is_set()
            return b"", b""
        stopped.set()
        raise subprocess.TimeoutExpired(command, timeout)

    @contextmanager
    def launch(*_args, **_options):
        yield SimpleNamespace(communicate=communicate), killed.set

    monkeypatch.setattr(platform, "process_tree", launch)
    with pytest.raises(platform.ProcessCancelled):
        platform.run_process(command, timeout=10, cancelled=stopped)
    assert killed.is_set()


def test_windows_isolation_environment_uses_a_private_home(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(platform, "WINDOWS", True)
    monkeypatch.setenv("SYSTEMROOT", r"C:\Windows")
    monkeypatch.setenv("COMSPEC", r"C:\Windows\System32\cmd.exe")
    monkeypatch.setenv("PATHEXT", ".EXE;.CMD")
    monkeypatch.setenv("ASES_FIXTURE_TOKEN", "fixture-placeholder")
    home = tmp_path / "private"
    home.mkdir()
    env = resolve_isolation("auto").environment(home, bin_dirs=(tmp_path / "node",))
    assert "isolation=none" in capsys.readouterr().err
    assert env["HOME"] == env["USERPROFILE"] == str(home)
    assert env["TEMP"] == env["TMP"] == str(home / "tmp") and (home / "tmp").is_dir()
    assert env["SYSTEMROOT"] == r"C:\Windows" and env["PATHEXT"] == ".EXE;.CMD"
    assert env["SHELL"] == env["COMSPEC"] and "ASES_FIXTURE_TOKEN" not in env
    assert env["PATH"].split(os.pathsep)[0] == str(tmp_path / "node")
    with pytest.raises(ValueError, match="bwrap.*unavailable on native Windows"):
        resolve_isolation("bwrap")
    with pytest.raises(SystemExit, match="2"):
        cli.main(["doctor", "--isolation", "bwrap"])
    assert "bwrap isolation is unavailable on native Windows" in capsys.readouterr().err


def test_windows_pi_resolves_the_npm_entry_and_passes_git_bash(monkeypatch, tmp_path):
    monkeypatch.setattr(platform, "WINDOWS", True)
    monkeypatch.setattr(config, "REPO_ROOT", tmp_path)
    tools = tmp_path / ".tools"
    pi_root = tools / "node_modules/@earendil-works/pi-coding-agent"
    entry = pi_root / "dist/cli script.js"
    entry.parent.mkdir(parents=True)
    entry.touch()
    (pi_root / "package.json").write_text('{"bin":{"pi":"dist/cli script.js"}}', encoding="utf-8")
    shim = tools / "node_modules/.bin/pi.cmd"
    shim.parent.mkdir()
    shim.touch()
    node = tools / "node/node.exe"
    node.parent.mkdir()
    node.touch()
    git = tmp_path / "Git/cmd/git.exe"
    bash = git.parent.parent / "bin/bash.exe"
    bash.parent.mkdir(parents=True)
    bash.touch()
    monkeypatch.delenv("ASES_GIT_BASH", raising=False)
    monkeypatch.delenv("ASES_NODE_BIN", raising=False)
    monkeypatch.setenv("ASES_PI_BIN", str(shim))
    monkeypatch.setattr(windows.shutil, "which", lambda candidate: str(git) if candidate == "git.exe" else candidate)

    def version(command, **kwargs):
        assert kwargs["env"]["HOME"] == kwargs["env"]["USERPROFILE"]
        assert "core.longpaths=true" in platform.git_command("status")
        if command == [str(node), "--version"]:
            return SimpleNamespace(stdout="v22.19.0\n", returncode=0)
        assert command == [str(node), str(entry), "--version"]
        return SimpleNamespace(stdout="1.5.2\n", returncode=0)

    monkeypatch.setattr(platform, "run_process", version)
    kernel = kernels.resolve_kernel("pi")
    assert kernel.binary == entry and kernel.shell == bash
    assert windows.pi_entry(str(shim)) == entry

    def run(command, workdir, home, env, **kwargs):
        assert command[:2] == [str(node), str(entry)] and command[-1] == "Read a path with spaces."
        assert kwargs["prompt"] == "中文提示".encode("utf-8")
        assert env["PATH"].split(os.pathsep)[0] == str(node.parent)
        assert env["USERPROFILE"] == str(home) and env["SCA_MODEL_KEY"] == "dummy"
        assert json.loads((home / "pi/settings.json").read_text(encoding="utf-8"))["shellPath"] == str(bash)
        return pi.AgentResult("ok", 0, 0, home / "log", False)

    monkeypatch.setattr(pi, "run_local", run)
    runner = pi.LocalPiRunner(str(kernel.binary), str(kernel.node), runs_dir=tmp_path / "r", port=42, shell=kernel.shell)
    assert runner.run(tmp_path, "中文提示", pi.scaled(1000, system_append="Read a path with spaces."),
                      run_id="A-task-r0").final_text == "ok"


def test_windows_opencode_uses_the_native_package_instead_of_a_shim(monkeypatch, tmp_path):
    monkeypatch.setattr(platform, "WINDOWS", True)
    monkeypatch.setattr(config, "REPO_ROOT", tmp_path)
    shim = tmp_path / "opencode.cmd"
    native = tmp_path / ".tools/node_modules/opencode-windows-x64-baseline/bin/opencode.exe"
    monkeypatch.setenv("ASES_OPENCODE_BIN", str(shim))
    monkeypatch.setattr(windows.shutil, "which", lambda candidate: candidate if candidate in {str(shim), str(native)} else None)
    assert kernels._executable("opencode") == native


@pytest.mark.parametrize("name", ["../a.py", "/a.py", "C:a.py", "C:/a.py", "//server/a.py", r"pkg\a.py",
                                  "a.py:x", "NUL.py", "COM1.txt", "a.py.", "dir/.ENV", "dir/.Env.Local"])
def test_windows_unsafe_repository_paths_are_rejected(monkeypatch, tmp_path, name):
    monkeypatch.setattr(platform, "WINDOWS", True)
    assert repo_path(tmp_path, name) is None
    with pytest.raises(ValueError, match="relative to the repo"):
        patched_files(tmp_path, [{"file": name, "old": "1", "new": "2"}], label="test")


def test_windows_address_resolution_rejects_encoded_streams(monkeypatch, tmp_path):
    monkeypatch.setattr(platform, "WINDOWS", True)
    assert "No readable source" in resolve(tmp_path, "a.py%3Ax")


def test_replace_keeps_crlf_and_utf8(tmp_path):
    name = "folder/code.py"
    path = tmp_path / name
    path.parent.mkdir()
    path.write_bytes("# 说明\r\none = 1\r\ntwo = 2\r\n".encode("utf-8"))
    result = _apply_replace(tmp_path, name, "one = 1\ntwo = 2", "one = 3\ntwo = 4", standalone=True)
    assert result.startswith("replace applied") and "+++ b/folder/code.py" in result
    assert path.read_bytes() == "# 说明\r\none = 3\r\ntwo = 4\r\n".encode("utf-8")


def test_cli_reconfigures_legacy_windows_stdout_and_stderr(monkeypatch):
    monkeypatch.setattr(platform, "WINDOWS", True)
    output = io.BytesIO()
    stdout = io.TextIOWrapper(output, encoding="gbk")
    stderr = io.TextIOWrapper(io.BytesIO(), encoding="gbk")
    monkeypatch.setattr(sys, "stdout", stdout)
    monkeypatch.setattr(sys, "stderr", stderr)
    with pytest.raises(SystemExit, match="0"):
        cli.main(["--help"])
    stdout.flush()
    assert "检查本地安装" in output.getvalue().decode("utf-8")
    assert stdout.errors == stderr.errors == "replace" and stderr.encoding == "utf-8"


def test_windows_pipe_reader_can_poll_an_empty_pipe(monkeypatch):
    monkeypatch.setattr(platform, "WINDOWS", True)
    read_fd, write_fd = os.pipe()
    with os.fdopen(read_fd, "rb") as reader, os.fdopen(write_fd, "wb") as writer:
        with _pipe_reader(reader) as read:
            try:
                assert read(0.01) is None
                writer.write(b"output\n")
                writer.flush()
                assert read(2) == b"output\n"
            finally:
                writer.close()
            assert read(2) == b""
