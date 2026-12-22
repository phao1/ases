"""Serve the technical portal and queue comparisons and benchmark batches."""

from __future__ import annotations

import errno
import ipaddress
import json
import math
import re
import socket
import sys
from collections import defaultdict, deque
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from queue import Queue
from tempfile import TemporaryDirectory
from threading import Lock, Thread
from time import time
from urllib.parse import parse_qs, unquote, urlsplit
from uuid import uuid4

from ases import abilities, config, eval_archive, eval_controller, eval_diagnosis, eval_dispatch, eval_experiments
from ases import eval_holdout, eval_iteration, eval_observability, eval_report, eval_share
from ases import eval_platform as platform_api
from ases.agents.isolation import Isolation, isolation_choice, resolve_isolation
from ases.agents.kernels import KernelUnavailable
from ases.batch import ACTIVE, BatchJob, BatchSpec, batch_state, interrupt_batch, saved_progress, status_view
from ases.batch_progress import markdown as batch_markdown, records
from ases.compare import CompareRuntime, CompareSpec, ComparisonJob, estimate
from ases.compare.report import add_charts, group_view
from ases.eval_catalog import catalog_defaults
from ases.eval_platform import EvalPlatform, EvalPlatformError
from ases.eval_settings import EvalConnection
from ases.eval_tasks import EvalTasks
from ases.ledger import Ledger
from ases.portal_options import PortalOptions, discover_models
from ases.result_archive import export_results

_JOB_ID = r"[0-9a-f]{32}"
_ROUTE = re.compile(rf"/api/jobs/({_JOB_ID})(?:/(report|report\.md|cancel))?")
_BATCH_ROUTE = re.compile(rf"/api/batches/({_JOB_ID})(?:/(report|report\.md|export|cancel|resume|retry))?")
_EVAL_RUN_ROUTE = re.compile(r"/api/eval/runs/([1-9][0-9]{0,18})(/attempts)?")
_EVAL_JOB_ROUTE = re.compile(rf"/api/eval/jobs/({_JOB_ID})/([1-9][0-9]{{0,18}})/(.+)")
_EVAL_STOP_ROUTE = re.compile(rf"/api/jobs/({_JOB_ID})/stop")
_MAX_REQUEST = 65_536


def _file(path: Path) -> Path:
    if path.is_symlink() or not path.is_file():
        raise FileNotFoundError(path.name)
    return path


def _read_json(path: Path) -> dict:
    return json.loads(_file(path).read_text(encoding="utf-8"))


class JobQueue:
    def __init__(self, path: Path, batches: Path, options: PortalOptions, max_usd: float) -> None:
        self.path, self.batches = path.resolve(), batches.resolve()
        if self.path == self.batches:
            raise ValueError("自己的任务和批量任务需要各自的运行目录。")
        self.eval_tasks: EvalTasks | None = None
        self.options, self.max_usd = options, max_usd
        for root in (self.path, self.batches):
            root.mkdir(parents=True, exist_ok=True, mode=0o700)
        for path in self.batches.iterdir():
            try:
                interrupt_batch(self.directory(path.name, batch=True))
            except (OSError, ValueError, KeyError):
                continue
        self.queue: Queue[ComparisonJob | BatchJob | None] = Queue()
        self.pending: dict[str, ComparisonJob | BatchJob] = {}
        self.lock = Lock()
        self.worker = Thread(target=self._work, name="ases-portal-jobs", daemon=True)
        self.worker.start()

    def _work(self) -> None:
        while (job := self.queue.get()) is not None:
            try:
                job.run()
            except Exception as exc:
                print(f"Portal job {job.id}: {self.options.redact.text(job.redact.text(str(exc)))}", file=sys.stderr)
            finally:
                with self.lock:
                    if isinstance(job, BatchJob):
                        job.close()
                    if self.pending.get(job.id) is job:
                        del self.pending[job.id]
            del job

    def _enqueue(self, job: ComparisonJob | BatchJob) -> str:
        with self.lock:
            self.pending[job.id] = job
            self.queue.put(job)
        return job.id

    def submit(self, data: dict) -> str:
        confirmed = data.pop("confirm_cost", None) is True
        runtime = self.options.runtime_for(data.get("model_profile"), data.get("model_config"))
        profile = runtime.profile
        if profile.has_price and not confirmed:
            raise _RequestError(400, "请确认费用上限后再开始。", field="launch-confirm")
        if not profile.has_price:
            data["budget_usd"] = 0
        spec = CompareSpec.parse(data)
        if profile.has_price and spec.budget_usd > self.max_usd:
            raise _RequestError(400, f"Budget exceeds the portal maximum of ${self.max_usd:g}", field="budget_usd")
        if hint := self.options.missing_key_hint(runtime):
            raise _RequestError(400, hint, field="model_profile")
        job_id = uuid4().hex
        try:
            job = ComparisonJob(spec, self.path / job_id, runtime=runtime, job_id=job_id,
                                omit=(self.path, self.batches))
        except KernelUnavailable as exc:
            raise _RequestError(400, f"所选内核无法启动。{exc}", field="kernel") from None
        except OSError as exc:
            raise _job_save_error(exc) from None
        return self._enqueue(job)

    def submit_batch(self, data: dict) -> str:
        key = data.get("suite")
        if not isinstance(key, str) or not key:
            raise _RequestError(400, "请选择评测集。", field="suite")
        confirmed = data.pop("confirm_cost", None) is True
        try:
            suite = self.options.suites.get(key)
        except ValueError as exc:
            raise _RequestError(400, str(exc), field="suite") from None
        spec = BatchSpec.parse({
            "model_profile": self.options.runtime.profile.name, "kernel": self.options.default_kernel(),
            "isolation": isolation_choice(self.options.runtime.isolation), "groups": suite.default_groups,
            "small_window": suite.default_windows[0], "big_window": suite.default_windows[1],
            **data, "suite": suite.id,
        })
        try:
            available_tasks = self.options.suites.tasks(suite)
        except ValueError as exc:
            raise _RequestError(400, str(exc), field="suite") from None
        tasks = spec.selection.select(available_tasks)
        runtime = self.options.runtime_for(spec.model_profile, spec.model_config)
        spec.validate(runtime.profile, tasks, max_usd=self.max_usd, confirmed=confirmed)
        if not runtime.profile.has_price:
            spec = replace(spec, budget_usd=None)
        if hint := self.options.missing_key_hint(runtime):
            raise _RequestError(400, hint, field="model_profile")
        try:
            kernel = self.options.kernel(spec.kernel)
        except ValueError as exc:
            raise _RequestError(400, str(exc), field="kernel") from None
        try:
            isolation = resolve_isolation(spec.isolation, warn=False) if kernel.local else Isolation()
        except ValueError as exc:
            raise _RequestError(400, str(exc), field="isolation") from None
        try:
            job = BatchJob.create(self.batches / uuid4().hex, suite, spec, tasks, runtime,
                                  kernel, isolation, self.options.glossary)
        except OSError as exc:
            raise _job_save_error(exc) from None
        return self._enqueue(job)

    def resume_batch(self, job_id: str, *, retry: bool = False) -> str:
        path = self.directory(job_id, batch=True)
        state = batch_state(path)
        if state["status"] in ACTIVE:
            raise ValueError("这项任务仍在运行或排队。")
        runtime = self.options.runtime_for(state["spec"]["model_profile"], state["spec"].get("model_config"))
        if runtime.profile.has_price and (state["spec"].get("budget_usd") or 0) > self.max_usd:
            raise ValueError("原费用上限超过当前门户允许的上限。")
        kernel = self.options.kernel(state["kernel"])
        return self._enqueue(BatchJob.reopen(path, runtime, kernel, self.options.glossary, retry=retry))

    def directory(self, job_id: str, *, batch: bool = False) -> Path:
        if not re.fullmatch(_JOB_ID, job_id):
            raise FileNotFoundError("Unknown job")
        path = (self.batches if batch else self.path) / job_id
        if path.is_symlink() or not path.is_dir():
            raise FileNotFoundError("Unknown job")
        return path

    def history(self, *, batch: bool = False) -> list[dict]:
        jobs = []
        root = self.batches if batch else self.path
        for path in root.iterdir():
            try:
                job = _read_json(self.directory(path.name, batch=batch) / "job.json")
                base = {key: job[key] for key in ("id", "status", "created_at", "finished_at")}
                details = ({"title": job["title"], "kind": "batch", "task_count": job["task_count"]} if batch
                           else {"source": job["spec"]["source"], "mode": job["spec"]["mode"], "kind": "compare"})
                jobs.append(base | details)
            except (OSError, ValueError, KeyError):
                continue
        return sorted(jobs, key=lambda job: job["created_at"], reverse=True)

    def batch_status(self, job_id: str) -> dict:
        path = self.directory(job_id, batch=True)
        with self.lock:
            job = self.pending.get(job_id)
        return job.snapshot() if isinstance(job, BatchJob) else status_view(batch_state(path), saved_progress(path))

    def batch_report(self, job_id: str) -> tuple[dict, dict]:
        path = self.directory(job_id, batch=True)
        with self.lock:
            job = self.pending.get(job_id)
        progress = job.progress if isinstance(job, BatchJob) else saved_progress(path)
        return batch_state(path), progress.report()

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

    def cancel(self, job_id: str, *, batch: bool = False) -> str:
        path = self.directory(job_id, batch=batch)
        with self.lock:
            job = self.pending.get(job_id)
            if job is None or isinstance(job, BatchJob) != batch:
                return _read_json(path / "job.json")["status"]
            status = job.cancel()
            if batch and status == "cancelled":
                del self.pending[job_id]
            return status

    def close(self) -> None:
        if self.eval_tasks is not None:
            self.eval_tasks.close()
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


def _batch_archive(path: Path) -> bytes:
    with TemporaryDirectory(prefix="ases-portal-export-") as directory:
        root = Path(directory)
        snapshot = root / path.name
        snapshot.mkdir()
        for name in ("job.json", "exp.json", "tasks.jsonl"):
            (snapshot / name).write_bytes(_file(path / name).read_bytes())
        for name in ("results.jsonl", "ledger.jsonl"):
            with (snapshot / name).open("w", encoding="utf-8", newline="\n") as stream:
                for row in records(_file(path / name)):
                    stream.write(json.dumps(row, ensure_ascii=False) + "\n")
        archive = root / "results.zip"
        export_results(archive, [snapshot], runs=root, summary_only=True, sanitize=True)
        return archive.read_bytes()


class PortalServer(ThreadingHTTPServer):
    eval_connection: EvalConnection

    def server_close(self) -> None:
        try:
            if hasattr(self, "jobs"):
                self.jobs.close()
        finally:
            super().server_close()


class _IPv6PortalServer(PortalServer):
    address_family = socket.AF_INET6


def make_server(host: str = "127.0.0.1", port: int = 8765, *, jobs_dir: Path | None = None,
                batches_dir: Path | None = None, max_usd: float = 3, allow_remote: bool = False,
                runtime: CompareRuntime | None = None, models_file: Path | None = None,
                eval_platform: EvalPlatform | None = None, eval_base_url: str | None = None,
                auto_connect: bool = False) -> PortalServer:
    local = _loopback(host)
    if not local and not allow_remote:
        raise ValueError("Use a loopback bind address or pass --allow-remote")
    if not math.isfinite(max_usd) or max_usd < 0:
        raise ValueError("The portal budget maximum must be finite and nonnegative")
    if runtime is None and models_file is not None:
        from ases.models import select_profile
        runtime = CompareRuntime.from_env(select_profile(models_file))
    settings = CompareRuntime.from_env() if runtime is None else runtime
    options = PortalOptions(settings, models_file)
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

        def _send(self, status: int, body: bytes, mime: str, *, filename: str | None = None,
                  clipped_at: int | None = None) -> None:
            self.send_response(status)
            self.send_header("Content-Type", mime if mime in {"application/zip", "application/octet-stream"}
                             else f"{mime}; charset=utf-8")
            if filename is not None:
                self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
            if mime == "application/zip" or filename == "ases-diagnostics.txt":
                self.send_header("Cross-Origin-Resource-Policy", "same-origin")
            if clipped_at is not None:
                self.send_header("X-ASES-Clipped-At-Bytes", str(clipped_at))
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
            public = options.redact.json(redactor.json(data))
            self._send(status, json.dumps(public, ensure_ascii=False, allow_nan=False).encode(),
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
                self._json(exc.code, exc.payload())
            except EvalPlatformError as exc:
                status = exc.status
                self._json(400 if status is None else status if 400 <= status < 500 else 502, {"error": str(exc)})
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
                profile = options.profile(spec.model_profile, spec.model_config)
                result = estimate(spec, profile, omit=options.private_paths)
                self._json(200, {**result, "max_usd": max_usd})
            elif path == "/api/options":
                self._json(200, {**options.public(max_usd), "can_edit_models": local})
            elif path.startswith("/api/eval/"):
                self._get_eval(path, query)
            elif path == "/api/models/edit":
                if not local:
                    raise _RequestError(403, "请通过本机门户修改模型配置。")
                fields = _estimate_fields(query)
                if fields.keys() - {"model_profile", "model_config"}:
                    raise ValueError("请选择已配置的模型。")
                editable = options.editable_profile(fields.get("model_profile"), fields.get("model_config"))
                self._send(200, json.dumps(editable, ensure_ascii=False).encode(), "application/json")
            elif path in {"/api/jobs", "/api/batches"}:
                batches = server.jobs.history(batch=True)
                if server.jobs.eval_tasks is not None:
                    batches.extend(server.jobs.eval_tasks.history())
                if path == "/api/batches":
                    self._json(200, {"batches": sorted(batches, key=lambda job: job["created_at"], reverse=True)})
                else:
                    jobs = [*server.jobs.history(), *batches]
                    self._json(200, {"jobs": sorted(jobs, key=lambda job: job["created_at"], reverse=True),
                                     "max_usd": max_usd})
            elif match := (_BATCH_ROUTE.fullmatch(path) or _ROUTE.fullmatch(path)):
                job_id, artifact = match.groups()
                if artifact in {None, "report"} and server.jobs.eval_tasks is not None:
                    try:
                        snapshot = server.jobs.eval_tasks.get(job_id)
                    except FileNotFoundError:
                        pass
                    else:
                        snapshot["can_download_logs"] = local and eval_archive.allowed(snapshot)
                        snapshot.pop("optimization_report", None)
                        review = snapshot.get("diagnosis") or {}
                        if (snapshot["can_download_logs"] and snapshot.get("finished_at")
                                and review.get("status") == "ready" and (review.get("performance") or {}).get("panels")):
                            try:
                                snapshot["optimization_report"] = eval_share.optimization_report(review)
                            except (AttributeError, KeyError, TypeError, ValueError):
                                # A legacy or incomplete diagnosis must not hide the underlying job.
                                pass
                        self._json(200, snapshot)
                        return
                if path.startswith("/api/batches/"):
                    self._get_batch(job_id, artifact)
                    return
                if artifact is None:
                    self._json(200, server.jobs.status(job_id))
                elif artifact == "report":
                    self._json(200, _read_json(server.jobs.directory(job_id) / "report.json"))
                elif artifact == "report.md":
                    report_path = _file(server.jobs.directory(job_id) / "report.md")
                    report = options.redact.text(redactor.text(report_path.read_text(encoding="utf-8")))
                    self._send(200, report.encode(), "text/markdown")
                else:
                    raise _RequestError(405, "Use POST to cancel a job")
            else:
                raise _RequestError(404, "Unknown portal route")

        def _eval_client(self, *, catalog: bool = False) -> EvalPlatform:
            if not local and not catalog:
                raise _RequestError(403, "请通过本机门户访问评测平台。")
            connection = server.eval_connection
            client = connection.tasks.client
            if client is None:
                raise _RequestError(503, connection.public()["issue"] or "评测平台尚未连接。请先在门户保存连接设置。")
            return client

        def _local_eval_settings(self) -> EvalConnection:
            if not local or not _loopback(self.client_address[0]):
                raise _RequestError(403, "请在运行门户的电脑上设置评测平台。")
            return server.eval_connection

        def _download_eval_logs(self, job_id: str) -> None:
            tasks = self._local_eval_settings().tasks
            if self.headers.get("Sec-Fetch-Site") not in (None, "same-origin", "none"):
                raise _RequestError(403, "请从本机门户下载原始日志。")
            job = tasks.get(job_id)
            if not eval_archive.allowed(job):
                raise _RequestError(403, "正式评测不提供原始日志包。")
            job["can_download_logs"] = True
            self.send_response(200)
            self.send_header("Content-Type", "application/zip")
            self.send_header("Content-Disposition", f'attachment; filename="ases-logs-{job_id}.zip"')
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Cross-Origin-Resource-Policy", "same-origin")
            self.send_header("Connection", "close")
            self.close_connection = True
            self.end_headers()
            try:
                eval_archive.write_archive(self.wfile, tasks, job)
            except OSError:
                # The browser closed the download. Never append an HTTP error to a ZIP.
                return

        def _get_eval(self, path: str, query: str) -> None:
            try:
                fields = parse_qs(query, keep_blank_values=True, max_num_fields=2)
            except ValueError:
                raise _RequestError(400, "评测平台查询参数过多。") from None
            if any(len(values) != 1 for values in fields.values()):
                raise _RequestError(400, "评测平台查询参数不能重复。")
            if path == "/api/eval/settings" and not fields:
                self._json(200, self._local_eval_settings().public())
                return
            if path == "/api/eval/analysis-models" and not fields:
                self._local_eval_settings()
                try:
                    names = eval_diagnosis.analysis_models()
                except ValueError as exc:
                    raise _RequestError(502, str(exc)) from None
                self._json(200, {"models": names})
                return
            if match := re.fullmatch(rf"/api/eval/jobs/({_JOB_ID})/(analysis\.html|iteration\.md|diagnostics\.(?:zip|txt))", path):
                shared = match[2].startswith("diagnostics.")
                if shared and self.headers.get("Sec-Fetch-Site") not in (None, "same-origin", "none"):
                    raise _RequestError(403, "请从本机门户下载脱敏诊断。")
                if fields and fields != {"download": ["1"]}:
                    raise _RequestError(400, "报告参数有误。")
                job = self._local_eval_settings().tasks.get(match[1])
                review = job.get("diagnosis", {})
                if not eval_archive.allowed(job):
                    raise _RequestError(403, "正式验收不提供逐题诊断。")
                if review.get("status") != "ready" or not review.get("performance"):
                    raise _RequestError(404, "暂无性能报告，请在任务页面查看分析状态。")
                if shared:
                    if not review["performance"].get("panels"):
                        raise _RequestError(404, "暂无可分享的诊断数据。")
                    if match[2] == "diagnostics.txt":
                        try:
                            data = eval_share.brief(review)
                        except ValueError:
                            raise _RequestError(404, "当前记录缺少可核实的诊断数据。") from None
                        self._send(200, data, "text/plain", filename="ases-diagnostics.txt")
                    else:
                        self._send(200, eval_share.archive(review), "application/zip", filename="ases-diagnostics.zip")
                    return
                if match[2] == "iteration.md":
                    if not review["performance"].get("iteration"):
                        raise _RequestError(404, "此报告缺少迭代单，请重新分析。")
                    self._send(200, eval_iteration.handoff(review), "text/markdown",
                               filename=f"ases-iteration-{match[1]}.md")
                    return
                self._send(200, eval_report.render(review), "text/html",
                           filename=f"ases-analysis-{match[1]}.html" if fields else None)
                return
            if match := re.fullmatch(rf"/api/eval/jobs/({_JOB_ID})/logs\.zip", path):
                if query:
                    raise _RequestError(400, "下载日志不接受额外参数。")
                self._download_eval_logs(match[1])
                return
            if path == "/api/eval/experiments" and not fields:
                self._local_eval_settings()
                client = self._eval_client()
                presets = eval_experiments.catalog(client)
                if eval_controller.configured(client.base_url):
                    presets["auto_repair"] = True
                self._json(200, presets)
                return
            if not fields and (match := re.fullmatch(rf"/api/eval/experiments/({_JOB_ID})/repair-script", path)):
                manifest = self._local_eval_settings().tasks.repair_manifest(match[1])
                template = _file(config.REPO_ROOT / "scripts/eval_cli_repair.py").read_text(encoding="utf-8")
                script = template.replace("PACKAGES = ()", f"PACKAGES = {manifest!r}", 1)
                self._send(200, script.encode(), "application/octet-stream", filename="eval_cli_repair.py")
                return
            if match := _EVAL_JOB_ROUTE.fullmatch(path):
                self._get_eval_job(match[1], int(match[2]), match[3], fields)
                return
            client = self._eval_client(catalog=path in {"/api/eval/catalog", "/api/eval/tasks"})
            if path == "/api/eval/catalog" and not fields:
                suites = eval_dispatch.suite_choices(client.suites(), local=local and _loopback(self.client_address[0]))
                versions = client.versions() if suites else []
                local_models = {profile.model for name, source in options.model_configs.items() if name != "example"
                                for profile in source.profiles.values() if not profile.builtin}
                history, gateway_models, issue = [], [], {}
                if suites:
                    try:
                        history = client.recent_runs()
                    except EvalPlatformError as exc:
                        issue["history_issue"] = str(exc)
                    gateway_models = client.models()
                catalog = catalog_defaults(versions, history, local_models, gateway_models=gateway_models)
                self._json(200, {"suites": suites, **catalog, **issue,
                                 "abilities": [{"id": name, "needs": list(needs)} for name, needs in abilities.NEEDS.items()]})
            elif path == "/api/eval/tasks" and fields.keys() == {"suite"}:
                self._json(200, {"short_ids": eval_dispatch.task_ids(client, fields["suite"][0])})
            elif path == "/api/eval/runs" and fields.keys() <= {"suite", "page"}:
                suite = fields.get("suite", [None])[0]
                self._json(200, {"runs": client.runs(suite=eval_holdout.platform_suite(suite) if suite else suite,
                                                     page=int(fields.get("page", ["1"])[0]))})
            elif not fields and (match := _EVAL_RUN_ROUTE.fullmatch(path)):
                evaluation_id = int(match[1])
                if match[2]:
                    self._json(200, {"attempts": client.attempts(evaluation_id)})
                else:
                    self._json(200, {"run": client.run(evaluation_id)})
            else:
                raise _RequestError(400, "评测平台查询参数或路径有误。")

        def _get_eval_job(self, job_id: str, rep: int, route: str, fields: dict[str, list[str]]) -> None:
            if not local or not _loopback(self.client_address[0]):
                raise _RequestError(403, "请通过本机门户查看评测记录。")
            if fields and fields != {"download": ["1"]}:
                raise _RequestError(400, "下载参数有误，请使用页面上的下载按钮。")
            if rep >= 2**63:
                raise _RequestError(400, "评测轮次编号有误。")
            download = bool(fields)
            try:
                parts = [unquote(segment, errors="strict") for segment in route.split("/")]
            except UnicodeError:
                raise _RequestError(400, "评测记录的地址有误。") from None
            if parts == ["delivery"] and not download:
                self._json(200, server.eval_connection.tasks.inspect_delivery(job_id, rep))
                return
            client, eid = server.eval_connection.tasks.round_connection(job_id, rep)
            if parts == ["log"]:
                content, filename = client.run_log(eid, download=download), f"run-{eid}.log"
            elif len(parts) >= 2 and parts[0] == "attempts":
                aid = parts[1]
                match parts[2:]:
                    case [] if not download:
                        self._json(200, eval_observability.attempt(client, eid, aid))
                        return
                    case ["trace"] if not download:
                        self._json(200, eval_observability.trace(client, eid, aid))
                        return
                    case ["terminal"] if not download:
                        self._json(200, eval_observability.trace(client, eid, aid, terminal_only=True))
                        return
                    case ["artifacts", artifact]:
                        content, filename = client.artifact(eid, aid, artifact, download=download), "artifact.txt"
                    case ["model-io", name]:
                        content = client.model_io_file(eid, aid, name, download=download)
                        filename = re.sub(r"[^A-Za-z0-9_.-]", "_", name).strip(".-_")[:100] or "model-io.txt"
                    case ["rounds"]:
                        content, filename = client.rounds(eid, aid, download=download), "rounds.json"
                    case _:
                        raise _RequestError(400, "答题记录的地址有误。")
            else:
                raise _RequestError(400, "评测记录的地址有误。")
            if download:
                public = options.redact.bytes(redactor.bytes(content.data))
                self._send(200, public, "application/octet-stream", filename=filename,
                           clipped_at=platform_api.DOWNLOAD_BYTES if content.clipped else None)
            else:
                self._json(200, content.preview())

        def _get_batch(self, job_id: str, artifact: str | None) -> None:
            if artifact is None:
                self._json(200, server.jobs.batch_status(job_id))
            elif artifact in {"report", "report.md"}:
                state, report = server.jobs.batch_report(job_id)
                if artifact == "report":
                    self._json(200, report)
                else:
                    value = batch_markdown(state["title"], report, options.glossary,
                                           partial=state["status"] != "completed")
                    self._send(200, options.redact.text(redactor.text(value)).encode(), "text/markdown")
            elif artifact == "export":
                archive = _batch_archive(server.jobs.directory(job_id, batch=True))
                self._send(200, archive, "application/zip", filename=f"ases-{job_id}.zip")
            else:
                raise _RequestError(405, "请用任务页面上的操作按钮。")

        def _post(self, path: str) -> None:
            if self.headers.get("X-ASES-Portal") != "1":
                raise _RequestError(403, "X-ASES-Portal: 1 is required")
            if path == "/api/jobs":
                job_id = server.jobs.submit(self._body())
                self._json(202, {"id": job_id})
            elif path == "/api/batches":
                data = self._body()
                if data.get("source") == "eval-platform":
                    data.pop("source")
                    data["eval_set"] = data.pop("suite", None)
                    request_id = data.pop("request_id", None)
                    job_id = server.eval_connection.submit(data, request_id=request_id)
                else:
                    job_id = server.jobs.submit_batch(data)
                self._json(202, {"id": job_id})
            elif path == "/api/eval/experiments/preview":
                self._local_eval_settings()
                self._json(200, eval_experiments.preview(self._eval_client(), self._body()))
            elif path == "/api/eval/experiments":
                connection = self._local_eval_settings()
                body = self._body()
                holdout = body.pop("holdout", None)
                if body.keys() != {"selection", "digest", "request_id"} or not isinstance(body["request_id"], str):
                    raise _RequestError(400, "请先预览实验范围，再提交任务。")
                job_id = connection.submit({"experiment": body["selection"], "digest": body["digest"], "holdout": holdout},
                                           request_id=body["request_id"])
                self._json(202, {"id": job_id})
            elif match := re.fullmatch(rf"/api/eval/jobs/({_JOB_ID})/refresh-progress", path):
                connection = self._local_eval_settings()
                if self._body(optional=True):
                    raise _RequestError(400, "刷新进度仅使用原任务的运行编号。")
                self._json(202, {"queued": connection.tasks.refresh_progress(match[1])})
            elif match := re.fullmatch(rf"/api/eval/jobs/({_JOB_ID})/([1-9][0-9]{{0,18}})/refresh-traces", path):
                connection = self._local_eval_settings()
                if self._body(optional=True) or int(match[2]) >= 2**63:
                    raise _RequestError(400, "补取执行记录只使用本轮已保存的任务信息。")
                count = connection.tasks.refresh_traces(match[1], int(match[2]))
                self._json(202, {"queued": count})
            elif match := re.fullmatch(rf"/api/eval/experiments/({_JOB_ID})/retry-delivery", path):
                connection = self._local_eval_settings()
                body = self._body(optional=True)
                if body and (body.keys() != {"after_repair"} or body["after_repair"] is not True):
                    raise _RequestError(400, "重新提交仅使用原任务的程序和实验设置。")
                self._json(202, {"id": connection.retry_pair(match[1], after_repair=bool(body))})
            elif match := re.fullmatch(rf"/api/eval/experiments/({_JOB_ID})/diagnose", path):
                connection = self._local_eval_settings()
                body = self._body(optional=True)
                if body and (body.keys() != {"analysis_model"} or not isinstance(body["analysis_model"], str)):
                    raise _RequestError(400, "重新分析只接受分析模型 ID。")
                connection.tasks.retry_review(match[1], analysis_model=body.get("analysis_model"))
                self._json(202, {"id": match[1]})
            elif path in {"/api/eval/settings", "/api/eval/settings/test"}:
                connection = self._local_eval_settings()
                data = self._body()
                self._json(200, connection.test(data) if path.endswith("/test") else connection.save(data))
            elif path == "/api/eval/runs":
                client = self._eval_client()
                self._json(202, client.submit(self._body()))
            elif match := _EVAL_STOP_ROUTE.fullmatch(path):
                if not local or not _loopback(self.client_address[0]):
                    raise _RequestError(403, "请通过本机门户停止评测任务。")
                if self._body(optional=True):
                    raise _RequestError(400, "停止评测无需额外设置。")
                status = server.eval_connection.tasks.stop(match[1])
                self._json(200, {"id": match[1], "status": status})
            elif path == "/api/models/test":
                body = self._body()
                if body.keys() - {"name", "model_config"} or not isinstance(body.get("name"), str):
                    raise ValueError("请选择已配置的模型。")
                self._json(200, options.test(body["name"], body.get("model_config")))
            elif path == "/api/models/configure":
                if not local:
                    raise _RequestError(403, "请通过本机门户修改模型配置。")
                self._json(200, options.configure_local(self._body()))
            elif path == "/api/models/discover":
                if not local:
                    raise _RequestError(403, "请通过本机门户读取模型列表。")
                self._json(200, {"models": discover_models(self._body())})
            elif (match := _BATCH_ROUTE.fullmatch(path)) and match[2] in {"cancel", "resume", "retry"}:
                if self._body(optional=True):
                    raise _RequestError(400, "该操作无需额外设置。")
                if match[2] == "cancel":
                    self._json(200, {"id": match[1], "status": server.jobs.cancel(match[1], batch=True)})
                else:
                    server.jobs.resume_batch(match[1], retry=match[2] == "retry")
                    self._json(202, {"id": match[1], "status": "queued"})
            elif (match := _ROUTE.fullmatch(path)) and match[2] == "cancel":
                if self._body(optional=True):
                    raise _RequestError(400, "Cancel accepts an empty JSON object")
                self._json(200, {"id": match[1], "status": server.jobs.cancel(match[1])})
            else:
                raise _RequestError(404, "Unknown portal route")

    server_type = _IPv6PortalServer if ":" in host else PortalServer
    server = server_type((host, port), Handler)
    try:
        comparisons = jobs_dir or config.RUNS_DIR / "portal-jobs"
        server.jobs = JobQueue(comparisons, batches_dir or comparisons.parent / "portal-batches", options, max_usd)
        tasks = EvalTasks(server.jobs.path / "eval-tasks.sqlite3", None)
        server.jobs.eval_tasks = tasks
        server.eval_connection = EvalConnection(server.jobs.path / "eval-platform.json", tasks,
                                                base_url=eval_base_url, client=eval_platform, auto_connect=local and auto_connect)
        tasks.start()
    except BaseException:
        server.server_close()
        raise
    if not local:
        print("Warning: remote portal clients can launch paid jobs and run test commands.", file=sys.stderr)
    return server


class _RequestError(Exception):
    def __init__(self, code: int, message: str, *, field: str | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.field = field

    def payload(self) -> dict:
        return {"error": str(self), **({"field": self.field} if self.field else {})}


def _job_save_error(exc: OSError) -> _RequestError:
    winerror = getattr(exc, "winerror", None)
    if winerror in {32, 33}:
        hint = "任务文件正被其他程序占用。请关闭占用文件的程序后重试。"
    elif isinstance(exc, PermissionError):
        hint = "系统拒绝写入。请确认任务运行目录可写，且任务文件未被其他程序占用。"
    elif exc.errno == errno.ENOSPC:
        hint = "磁盘空间不足。请释放任务运行目录所在磁盘的空间。"
    elif isinstance(exc, FileNotFoundError):
        hint = "找不到任务运行目录或所需文件。请检查启动门户时指定的运行目录。"
    else:
        hint = "请确认任务运行目录可用且可写。"
    system_error = f"errno {exc.errno}" if exc.errno is not None else ""
    if winerror is not None:
        system_error = f"WinError {winerror}"
    prefix = f"保存任务文件失败（{system_error}）。" if system_error else "保存任务文件失败。"
    return _RequestError(500, prefix + hint)
