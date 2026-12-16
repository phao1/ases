import http.client
import io
import os
import shutil
import socket
import subprocess
import sys
import threading
from contextlib import contextmanager
from http.server import ThreadingHTTPServer
from pathlib import Path
from socketserver import BaseServer
from tempfile import TemporaryDirectory
from textwrap import dedent
from types import SimpleNamespace

import pytest

from ases import platform
from ases.gateway import proxy


@pytest.fixture(autouse=True)
def isolate_eval_controller(monkeypatch):
    """A developer's real controller must never be contacted by the test suite."""
    monkeypatch.delenv("ASES_EVAL_REPAIR_URL", raising=False)
    monkeypatch.delenv("ASES_EVAL_REPAIR_SSH", raising=False)
    monkeypatch.delenv("ASES_REPAIR_API_KEY", raising=False)


@pytest.fixture(autouse=True)
def hide_installed_docker(monkeypatch):
    """Kernel discovery may see fixture executables but must leave the host Docker alone."""
    which = shutil.which
    installed = which("docker")
    if installed is not None:
        def fixture_which(name, *args, **kwargs):
            path = which(name, *args, **kwargs)
            return None if name == "docker" and path == installed else path

        monkeypatch.setattr(shutil, "which", fixture_which)


@pytest.fixture
def local_workspace(monkeypatch):
    with TemporaryDirectory(prefix="ases-test-work-") as directory:
        monkeypatch.setenv("ASES_WORK_DIR", directory)
        yield Path(directory).resolve()


@pytest.fixture
def loopback_http(monkeypatch):
    """Run HTTP handlers in memory when the test sandbox restricts sockets."""
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    server_type = ThreadingHTTPServer
    try:
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
    except PermissionError:
        servers = {}

        class InProcessHTTPServer(ThreadingHTTPServer):
            def __init__(self, address, handler):
                assert address == ("127.0.0.1", 0)
                self.server_port = max(servers, default=30000) + 1
                BaseServer.__init__(self, (address[0], self.server_port), handler)
                self.stopped = threading.Event()
                servers[self.server_port] = self

            def serve_forever(self, poll_interval=0.5):
                self.stopped.wait()

            def shutdown(self):
                self.stopped.set()

            def server_close(self):
                del servers[self.server_port]

        def connect(client):
            assert client.host == "127.0.0.1"
            server = servers[client.port]
            request = io.BytesIO()

            def receive(mode):
                response = io.BytesIO()
                sock = SimpleNamespace(makefile=lambda *_: io.BytesIO(request.getvalue()), sendall=response.write)
                server.finish_request(sock, server.server_address)
                return io.BytesIO(response.getvalue())

            client.sock = SimpleNamespace(sendall=request.write, makefile=receive, close=request.close)

        server_type = InProcessHTTPServer
        monkeypatch.setattr(proxy, "ThreadingHTTPServer", server_type)
        monkeypatch.setattr(http.client.HTTPConnection, "connect", connect)

    @contextmanager
    def serve(handler):
        with server_type(("127.0.0.1", 0), handler) as server:
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
            thread.start()
            try:
                yield server.server_port
            finally:
                server.shutdown()
                thread.join()

    return serve


@pytest.fixture
def symlink():
    def make(path, target, *, target_is_directory=False):
        try:
            path.symlink_to(target, target_is_directory=target_is_directory)
        except OSError as exc:
            if platform.WINDOWS and exc.winerror in (5, 1314):
                pytest.skip("Windows symbolic links require Developer Mode or symlink privileges")
            raise

    return make


@pytest.fixture
def fake_pi(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    monkeypatch.setenv("PATH", str(bin_dir), prepend=os.pathsep)
    launchers = set()
    pi_scripts = set()

    def make(source, name="pi", *, directory=bin_dir):
        if platform.WINDOWS and name == "pi":
            package = directory / "node_modules/@earendil-works/pi-coding-agent"
            package.mkdir(parents=True, exist_ok=True)
            (package / "package.json").write_text('{"bin":{"pi":"cli.js"}}', encoding="utf-8", newline="\n")
            (directory / "pi.cmd").touch()
            path = package / "cli.js"
            pi_scripts.add(path.resolve())
        elif platform.WINDOWS:
            path = directory / f"{name}.exe"
            launchers.add(path.resolve())
        else:
            path = directory / name
        path.write_text(f"#!{sys.executable}\n" + dedent(source), encoding="utf-8", newline="\n")
        if not platform.WINDOWS:
            path.chmod(0o755)
        return path

    if platform.WINDOWS:
        make("print('v22.19.0')", "node")
        monkeypatch.setenv("ASES_GIT_BASH", str(make("", "bash")))
        popen = subprocess.Popen

        def launch(command, *args, **kwargs):
            # Route only the fake npm executables to Python after normal kernel resolution.
            if isinstance(command, list) and Path(command[0]).absolute() in launchers:
                is_pi = len(command) > 1 and Path(command[1]).absolute() in pi_scripts
                command = [sys.executable, "-X", "utf8", *command[int(is_pi):]]
            return popen(command, *args, **kwargs)

        monkeypatch.setattr(subprocess, "Popen", launch)
    return make
