"""Serve the technical portal and queue paid comparisons on the local machine."""

from __future__ import annotations

import ipaddress
import json
import math
import re
import socket
import sys
from collections import defaultdict, deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from queue import Queue
from threading import Lock, Thread
from time import time
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from ases import config
from ases.compare import CompareRuntime, CompareSpec, ComparisonJob, estimate
from ases.compare.report import add_charts, group_view
from ases.ledger import Ledger

_JOB_ID = r"[0-9a-f]{32}"
_ROUTE = re.compile(rf"/api/jobs/({_JOB_ID})(?:/(report|report\.md|cancel))?")
_MAX_REQUEST = 65_536


def _file(path: Path) -> Path:
    if path.is_symlink() or not path.is_file():
        raise FileNotFoundError(path.name)
    return path


def _read_json(path: Path) -> dict:
    return json.loads(_file(path).read_text(encoding="utf-8"))


class JobQueue:
    def __init__(self, path: Path, runtime: CompareRuntime, max_usd: float) -> None:
        self.path, self.runtime, self.max_usd = path.resolve(), runtime, max_usd
        self.path.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.queue: Queue[ComparisonJob | None] = Queue()
        self.pending: dict[str, ComparisonJob] = {}
        self.lock = Lock()
        self.worker = Thread(target=self._work, name="ases-portal-jobs", daemon=True)
        self.worker.start()

    def _work(self) -> None:
        while (job := self.queue.get()) is not None:
            try:
                job.run()
            except Exception as exc:
                print(f"Portal job {job.id}: {job.redact.text(str(exc))}", file=sys.stderr)
            finally:
                with self.lock:
                    self.pending.pop(job.id, None)

    def submit(self, data: dict) -> str:
        if data.pop("confirm_cost", None) is not True:
            raise ValueError("Confirm the maximum spend to start the job")
        spec = CompareSpec.parse(data)
        if self.runtime.profile.has_price and spec.budget_usd > self.max_usd:
            raise ValueError(f"Budget exceeds the portal maximum of ${self.max_usd:g}")
        job_id = uuid4().hex
        job = ComparisonJob(spec, self.path / job_id, runtime=self.runtime, job_id=job_id, omit=(self.path,))
        with self.lock:
            self.pending[job.id] = job
            self.queue.put(job)
        return job.id

    def directory(self, job_id: str) -> Path:
        if not re.fullmatch(_JOB_ID, job_id):
            raise FileNotFoundError("Unknown job")
        path = self.path / job_id
        if path.is_symlink() or not path.is_dir():
            raise FileNotFoundError("Unknown job")
        return path

    def history(self) -> list[dict]:
        jobs = []
        for path in self.path.iterdir():
            try:
                job = _read_json(self.directory(path.name) / "job.json")
                jobs.append({key: job[key] for key in ("id", "status", "created_at", "finished_at")} |
                            {"source": job["spec"]["source"], "mode": job["spec"]["mode"]})
            except (FileNotFoundError, ValueError, KeyError):
                continue
        return sorted(jobs, key=lambda job: job["created_at"], reverse=True)

    def status(self, job_id: str) -> dict:
        path = self.directory(job_id)
        job = _read_json(path / "job.json")
        trace: dict[str, list[dict]] = defaultdict(list)
        with _file(path / "events.jsonl").open(encoding="utf-8") as stream:
            last_events = deque(maxlen=50)
            for line in stream:
                if not line.endswith("\n"):
                    break  # A progress append may still be in flight.
                event = json.loads(line)
                last_events.append(event)
                if event["type"] == "activity" and event["group"] == "C":
                    trace["C"].append({"action": event["kind"], "detail": event["detail"]})
        ledger_path = _file(path / "ledger.jsonl")
        ledger = Ledger(ledger_path)
        now = time()
        runs = []
        for group, state in job["groups"].items():
            started, finished = state.get("started_at"), state.get("finished_at")
            end = now if finished is None else finished
            seconds = 0.0 if started is None else max(0.0, end - started)
            runs.append(group_view(group, state["status"], state["window"], ledger.attempt_entries(state["run_id"]),
                                   trace=trace[group], seconds=seconds))
        spec = job["spec"]
        job.update(events=list(last_events), lanes=add_charts(runs, spec["small_window"], spec["big_window"]),
                   ledger={"cost_usd": ledger.total_cost(), "calls": sum(run["calls"] for run in runs)})
        if _regular_report(path / "report.json"):
            job.update(report=f"/api/jobs/{job_id}/report", report_md=f"/api/jobs/{job_id}/report.md")
        return job

    def cancel(self, job_id: str) -> str:
        with self.lock:
            job = self.pending.get(job_id)
        return job.cancel() if job else _read_json(self.directory(job_id) / "job.json")["status"]

    def close(self) -> None:
        with self.lock:
            pending = list(self.pending.values())
        for job in pending:
            job.cancel()
        self.queue.put(None)
        self.worker.join()


def _regular_report(path: Path) -> bool:
    return path.is_file() and not path.is_symlink()


def _loopback(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _estimate_fields(query: str) -> dict:
    fields = {}
    for key, values in parse_qs(query, keep_blank_values=True, max_num_fields=20).items():
        if len(values) > 1 and key != "groups":
            raise ValueError("Duplicate estimate field")
        value = ",".join(values) if key == "groups" else values[0]
        if key in {"small_window", "big_window", "concurrency"}:
            fields[key] = int(value)
        elif key == "budget_usd":
            fields[key] = float(value)
        elif key == "sandbox_tests" and value in {"true", "false"}:
            fields[key] = value == "true"
        else:
            fields[key] = value
    return fields


class PortalServer(ThreadingHTTPServer):
    def server_close(self) -> None:
        try:
            if hasattr(self, "jobs"):
                self.jobs.close()
        finally:
            super().server_close()


class _IPv6PortalServer(PortalServer):
    address_family = socket.AF_INET6


def make_server(host: str = "127.0.0.1", port: int = 8765, *, jobs_dir: Path | None = None,
                max_usd: float = 3, allow_remote: bool = False, runtime: CompareRuntime | None = None) -> PortalServer:
    local = _loopback(host)
    if not local and not allow_remote:
        raise ValueError("Use a loopback bind address or pass --allow-remote")
    if not math.isfinite(max_usd) or max_usd < 0:
        raise ValueError("The portal budget maximum must be finite and nonnegative")
    settings = CompareRuntime.from_env() if runtime is None else runtime
    redactor = settings.redactor()
    page = (config.REPO_ROOT / "docs/portal/index.html").read_text(encoding="utf-8")
    page = page.replace('data-portal-mode="static"', 'data-portal-mode="live"', 1)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args: object) -> None:
            pass

        def setup(self) -> None:
            super().setup()
            if isinstance(self.connection, socket.socket):
                self.connection.settimeout(10)

        def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
            self._json(code, {"error": self.responses.get(code, ("Request failed",))[0]})

        def _send(self, status: int, body: bytes, mime: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", f"{mime}; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            if self.command != "HEAD":
                try:
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError):
                    pass

        def _json(self, status: int, data: dict) -> None:
            self._send(status, json.dumps(redactor.json(data), ensure_ascii=False, allow_nan=False).encode(),
                       "application/json")

        def _origin_ok(self) -> bool:
            host_header = self.headers.get("Host", "")
            origin = self.headers.get("Origin")
            try:
                target = urlsplit("//" + host_header)
            except ValueError:
                return False
            if local and not _loopback(target.hostname or ""):
                return False
            return origin is None or origin == f"http://{host_header}"

        def _body(self, *, optional: bool = False) -> dict:
            lengths = self.headers.get_all("Content-Length") or []
            if self.headers.get("Transfer-Encoding") or len(lengths) > 1:
                raise _RequestError(400, "Send a Content-Length with the JSON body")
            length = int(lengths[0]) if lengths else 0
            if length > _MAX_REQUEST:
                raise _RequestError(413, "Request body is too large")
            if length == 0 and optional:
                return {}
            if length <= 0:
                raise _RequestError(400, "A JSON body is required")
            if self.headers.get_content_type() != "application/json":
                raise _RequestError(415, "Content-Type must be application/json")
            raw = self.rfile.read(length)
            if len(raw) != length:
                raise _RequestError(400, "Incomplete JSON body")
            try:
                body = json.loads(raw.decode("utf-8"))
            except (ValueError, RecursionError):
                raise _RequestError(400, "Expected a valid JSON object") from None
            if not isinstance(body, dict):
                raise _RequestError(400, "Expected a JSON object")
            return body

        def do_GET(self) -> None:
            self._handle()

        def do_POST(self) -> None:
            self._handle()

        def _handle(self) -> None:
            if not self._origin_ok():
                self._json(403, {"error": "Request origin is not allowed"})
                return
            path, _, query = self.path.partition("?")
            try:
                if self.command == "POST":
                    self._post(path)
                else:
                    self._get(path, query)
            except _RequestError as exc:
                self._json(exc.code, {"error": str(exc)})
            except FileNotFoundError:
                self._json(404, {"error": "Job or report is unavailable"})
            except (ValueError, OverflowError) as exc:
                self._json(400, {"error": str(exc)})
            except (OSError, KeyError):
                self._json(500, {"error": "The portal could not read or write the job"})

        def _get(self, path: str, query: str) -> None:
            if path in {"/", "/index.html"}:
                self._send(200, page.encode(), "text/html")
            elif path == "/api/estimate":
                spec = CompareSpec.parse(_estimate_fields(query), estimate=True)
                self._json(200, {**estimate(spec, settings.profile, omit=settings.private_paths()), "max_usd": max_usd})
            elif path == "/api/jobs":
                self._json(200, {"jobs": server.jobs.history(), "max_usd": max_usd})
            elif match := _ROUTE.fullmatch(path):
                job_id, artifact = match.groups()
                if artifact is None:
                    self._json(200, server.jobs.status(job_id))
                elif artifact == "report":
                    self._json(200, _read_json(server.jobs.directory(job_id) / "report.json"))
                elif artifact == "report.md":
                    report_path = _file(server.jobs.directory(job_id) / "report.md")
                    self._send(200, redactor.text(report_path.read_text(encoding="utf-8")).encode(), "text/markdown")
                else:
                    raise _RequestError(405, "Use POST to cancel a job")
            else:
                raise _RequestError(404, "Unknown portal route")

        def _post(self, path: str) -> None:
            if self.headers.get("X-ASES-Portal") != "1":
                raise _RequestError(403, "X-ASES-Portal: 1 is required")
            if path == "/api/jobs":
                job_id = server.jobs.submit(self._body())
                self._json(202, {"id": job_id})
            elif (match := _ROUTE.fullmatch(path)) and match[2] == "cancel":
                if self._body(optional=True):
                    raise _RequestError(400, "Cancel accepts an empty JSON object")
                self._json(200, {"id": match[1], "status": server.jobs.cancel(match[1])})
            else:
                raise _RequestError(404, "Unknown portal route")

    server_type = _IPv6PortalServer if ":" in host else PortalServer
    server = server_type((host, port), Handler)
    try:
        server.jobs = JobQueue(jobs_dir or config.RUNS_DIR / "portal-jobs", settings, max_usd)
    except BaseException:
        server.server_close()
        raise
    if not local:
        print("Warning: remote portal clients can launch paid jobs and run test commands.", file=sys.stderr)
    return server


class _RequestError(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
