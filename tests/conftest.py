import http.client
import io
import os
import shutil
import socket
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

from ases.gateway import proxy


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
        yield Path(directory)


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
def fake_pi(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    monkeypatch.setenv("PATH", str(bin_dir), prepend=os.pathsep)

    def make(source, name="pi"):
        path = bin_dir / name
        path.write_text(f"#!{sys.executable}\n" + dedent(source), encoding="utf-8")
        path.chmod(0o755)
        return path

    return make
