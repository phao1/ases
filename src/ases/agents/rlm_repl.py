"""Deadline-aware transport for a persistent RLM subprocess or Docker container."""

from __future__ import annotations

import json
import os
import selectors
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from typing import BinaryIO
from uuid import uuid4

from ases import platform
from ases.agents.isolation import Isolation, Mount, python_mounts
from ases.agents.rlm_driver import MAX_BATCH_SIZE, MAX_FRAME_BYTES, encode

_DRIVER = Path(__file__).with_name("rlm_driver.py").resolve()
_PYTHON_FLAGS = ("-I", "-B", "-u", "-X", "utf8")
_DOCKER_ENV = ("PATH", "HOME", "USER", "XDG_CONFIG_HOME", "XDG_RUNTIME_DIR", "SSH_AUTH_SOCK",
               "DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG", "DOCKER_TLS", "DOCKER_TLS_VERIFY",
               "DOCKER_CERT_PATH", "DOCKER_API_VERSION")
_PROXY_VARS = ("HTTP_PROXY", "HTTPS_PROXY", "FTP_PROXY", "NO_PROXY", "ALL_PROXY")
POLL_S = 0.05


class ReplError(RuntimeError):
    pass


class ReplTimeout(ReplError):
    pass


class ReplCancelled(ReplError):
    pass


def time_left(deadline: float, cancelled: Event | None) -> float:
    if cancelled is not None and cancelled.is_set():
        raise ReplCancelled("RLM cancelled")
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise ReplTimeout("RLM timed out")
    return remaining


@dataclass(frozen=True)
class DockerRepl:
    image: str = field(default_factory=lambda: os.environ.get("ASES_RLM_IMAGE", "python:3.12-alpine"))

    def command(self, context: Path, name: str) -> list[str]:
        # Docker can inject proxies (including credentials) from the CLI configuration.
        proxy_env = [f"--env={key}=" for upper in _PROXY_VARS for key in (upper, upper.lower())]
        return ["docker", "run", "--rm", "-i", "--network", "none", "--read-only", "--memory", "1g",
                "--cpus", "1", "--pids-limit", "128", "--name", name,
                "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--entrypoint", "python",
                *proxy_env,
                "-v", f"{context}:/rlm-context.json:ro", "-v", f"{_DRIVER}:/rlm_driver.py:ro",
                "--", self.image, *_PYTHON_FLAGS, "/rlm_driver.py", "/rlm-context.json"]


@dataclass(frozen=True)
class LocalRepl:
    """Process isolation for trusted local runs and tests."""

    isolation: Isolation | None = None

    def command(self, context: Path, name: str) -> list[str]:
        return [sys.executable, *_PYTHON_FLAGS, str(_DRIVER), str(context)]

    def launch(self, context: Path, name: str) -> tuple[list[str], dict[str, str]]:
        if self.isolation is None and not platform.WINDOWS:
            return self.command(context, name), {}
        isolation = self.isolation or Isolation()
        home, work = (context.parent / child for child in ("home", "work"))
        home.mkdir(mode=0o700)
        env = isolation.environment(home)
        if not isolation.bwrap:
            return self.command(context, name), env
        work.mkdir()
        driver, data = Path("/opt/ases-rlm/driver.py"), Path("/opt/ases-rlm/context.json")
        mounts = (*python_mounts(), Mount(_DRIVER, driver), Mount(context, data))
        command = [str(Path(sys.executable).resolve()), *_PYTHON_FLAGS, str(driver), str(data)]
        return isolation.command(command, work, home, mounts=mounts), env


Backend = DockerRepl | LocalRepl
Query = Callable[[list[str], float], list[str]]


class ReplSession:
    def __init__(self, stdin: BinaryIO, stdout: BinaryIO, cancelled: Event | None, batch: bool) -> None:
        self.stdin, self.stdout = stdin, stdout
        self.cancelled, self.batch = cancelled, batch
        self.buffer = bytearray()
        self.thread = ThreadPoolExecutor(max_workers=1) if platform.WINDOWS else None
        if self.thread is None:
            for pipe in (stdin, stdout):
                os.set_blocking(pipe.fileno(), False)

    def close(self) -> None:
        if self.thread is not None:
            self.thread.shutdown()

    def _ready(self, pipe: BinaryIO, events: int, deadline: float) -> None:
        with selectors.DefaultSelector() as selector:
            selector.register(pipe, events)
            while not selector.select(min(POLL_S, time_left(deadline, self.cancelled))):
                pass

    def _transfer[T, A](self, pipe: BinaryIO, events: int, operation: Callable[[int, A], T],
                        argument: A, deadline: float) -> T:
        if self.thread is None:
            self._ready(pipe, events, deadline)
            return operation(pipe.fileno(), argument)
        future = self.thread.submit(operation, pipe.fileno(), argument)
        while not future.done():
            try:
                return future.result(timeout=min(POLL_S, time_left(deadline, self.cancelled)))
            except TimeoutError:
                continue
        return future.result()

    def _send(self, message: dict, deadline: float) -> None:
        data = memoryview(encode(message))
        if len(data) > MAX_FRAME_BYTES:
            raise ReplError("RLM REPL request exceeded the transport limit")
        while data:
            try:
                sent = self._transfer(self.stdin, selectors.EVENT_WRITE, os.write, data, deadline)
            except BlockingIOError:
                continue
            except BrokenPipeError:
                raise ReplError("RLM REPL stopped unexpectedly") from None
            data = data[sent:]

    def read(self, deadline: float) -> dict:
        time_left(deadline, self.cancelled)
        end = self.buffer.find(b"\n")
        while end < 0 and len(self.buffer) < MAX_FRAME_BYTES:
            try:
                chunk = self._transfer(self.stdout, selectors.EVENT_READ, os.read, 65_536, deadline)
            except BlockingIOError:
                continue
            if not chunk:
                raise ReplError("RLM REPL stopped unexpectedly")
            end = chunk.find(b"\n")
            if end >= 0:
                end += len(self.buffer)
            self.buffer.extend(chunk)
        if end < 0 or end >= MAX_FRAME_BYTES:
            raise ReplError("RLM REPL output exceeded the transport limit")
        try:
            message = json.loads(self.buffer[:end])
        except (ValueError, RecursionError):
            raise ReplError("Invalid RLM REPL response") from None
        del self.buffer[:end + 1]
        if not isinstance(message, dict):
            raise ReplError("Invalid RLM REPL response")
        return message

    def request(self, command: dict, query: Query, deadline: float) -> dict:
        self._send(command, deadline)
        while True:
            response = self.read(deadline)
            if response.get("op") == "result":
                return response
            prompts = response.get("prompts")
            limit = MAX_BATCH_SIZE if self.batch else 1
            if (response.get("op") != "query" or not isinstance(prompts, list) or not 1 <= len(prompts) <= limit
                    or any(not isinstance(prompt, str) for prompt in prompts)):
                raise ReplError("Invalid RLM REPL query")
            self._send({"op": "answers", "answers": query(prompts, deadline)}, deadline)


@contextmanager
def open_repl(backend: Backend, context: dict[str, str], info: dict, *, batch: bool,
              deadline: float, cancelled: Event | None) -> Iterator[ReplSession]:
    time_left(deadline, cancelled)
    docker = isinstance(backend, DockerRepl)
    if docker and platform.WINDOWS:
        raise ReplError("infra: Docker executable is unavailable in Windows source mode. Use --rlm-local.")
    name = f"ases-rlm-{uuid4().hex}"
    env = {key: os.environ[key] for key in _DOCKER_ENV if key in os.environ} if docker else {}
    with TemporaryDirectory(prefix="ases-rlm-") as temp, ExitStack() as stack:
        path = Path(temp) / "context.json"
        with path.open("w", encoding="utf-8", newline="\n") as file:
            for chunk in json.JSONEncoder().iterencode({"context": context, "context_info": info}):
                time_left(deadline, cancelled)
                file.write(chunk)
        if isinstance(backend, LocalRepl):
            command, env = backend.launch(path, name)
        else:
            command = backend.command(path, name)
        if batch:
            command.append("--batch")
        time_left(deadline, cancelled)
        try:
            process, kill = stack.enter_context(platform.process_tree(
                command, cwd=temp, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL))
        except FileNotFoundError:
            description = "Docker executable" if docker else "Python executable"
            raise ReplError(f"infra: {description} is unavailable for RLM") from None
        except OSError:
            raise ReplError("infra: Could not start the RLM REPL") from None
        session = None
        try:
            assert process.stdin is not None and process.stdout is not None
            session = ReplSession(process.stdin, process.stdout, cancelled, batch)
            try:
                if session.read(deadline).get("op") != "ready":
                    raise ReplError("Missing ready message")
            except (ReplTimeout, ReplCancelled):
                raise
            except ReplError:
                description = "Docker RLM REPL (check the daemon and image)" if docker else "local RLM REPL"
                raise ReplError(f"infra: Could not start the {description}") from None
            yield session
        finally:
            kill()
            process.wait()
            if session is not None:
                session.close()
            if docker:
                # Killing the Docker CLI alone does not necessarily stop the container.
                with suppress(OSError, subprocess.TimeoutExpired):
                    subprocess.run(["docker", "rm", "-f", name], env=env, timeout=8,
                                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
