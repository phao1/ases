"""Durable task dispatch and result collection for hosts embedding the eval platform."""

from __future__ import annotations

import json
import logging
import re
import sqlite3
from collections import defaultdict
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from threading import Event, Lock, Thread
from time import time
from uuid import uuid4

from ases import agent_package
from ases.eval_platform import RUNS_PAGE_SIZE, EvalPlatform, EvalPlatformError
from ases.eval_program import ensure_version

_LOG = logging.getLogger(__name__)
_FINAL = {"done", "partial", "failed", "aborted"}
_ENDED = {"complete", "rejected", "unconfirmed"}
_POLL = 15  # seconds between run-detail reads while a round is active
_REFRESH = 60  # re-read attempts and events at least this often, or whenever the run detail changes
_CONFIRM_TIMEOUT = 15 * 60  # full scans of the run list without a match before a dispatch is declared lost
_LATE_RESULTS_TIMEOUT = 10 * 60  # how long a finished run may keep missing per-task results
_CLAIM_LEASE = 120
_UPLOAD_LEASE = 900


class EvalTasks:
    """One instance per host service. The database survives shutdown and platform outages."""

    def __init__(self, database: Path, client: EvalPlatform | None) -> None:
        self.database = database
        self._package_dir = database.parent / "agent-packages"
        self._client_lock = Lock()
        self._clients: dict[str, EvalPlatform] = {}
        self._client = client
        if client is not None:
            self._clients[client.base_url] = client
        self._wake, self._stop = Event(), Event()
        self._worker: Thread | None = None
        with self._db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS jobs (
                    id TEXT PRIMARY KEY, endpoint TEXT NOT NULL, spec TEXT NOT NULL, created REAL NOT NULL,
                    request TEXT, package_file TEXT, package_sha256 TEXT
                );
                CREATE TABLE IF NOT EXISTS rounds (
                    job TEXT NOT NULL, rep INTEGER NOT NULL, label TEXT NOT NULL, phase TEXT NOT NULL,
                    due REAL, ticket TEXT, registration INTEGER, evaluation INTEGER, page INTEGER DEFAULT 1,
                    status TEXT NOT NULL, detail TEXT DEFAULT '{}', attempts TEXT DEFAULT '[]',
                    events TEXT DEFAULT '[]', error TEXT DEFAULT '', events_error TEXT DEFAULT '',
                    synced REAL, finished REAL, waiting REAL, PRIMARY KEY (job, rep)
                );
                CREATE INDEX IF NOT EXISTS eval_due ON rounds(due);
                CREATE TABLE IF NOT EXISTS confirmed_uploads (
                    endpoint TEXT NOT NULL, sha256 TEXT NOT NULL, version_ref TEXT NOT NULL,
                    PRIMARY KEY (endpoint, sha256)
                );
            """)
            db.execute("BEGIN IMMEDIATE")
            if "waiting" not in {column[1] for column in db.execute("PRAGMA table_info(rounds)")}:
                db.execute("ALTER TABLE rounds ADD COLUMN waiting REAL")
            job_columns = {column[1] for column in db.execute("PRAGMA table_info(jobs)")}
            for column in ("request", "package_file", "package_sha256"):
                if column not in job_columns:
                    db.execute(f"ALTER TABLE jobs ADD COLUMN {column} TEXT")

    @contextmanager
    def _db(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.database, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def start(self) -> None:
        if self._worker is None:
            with self._db() as db:
                # An upload interrupted by a restart continues now instead of after its lease.
                db.execute("UPDATE rounds SET due=?, ticket=NULL WHERE phase='upload' AND due IS NOT NULL", (time(),))
            self._stop.clear()
            self._worker = Thread(target=self._work, name="ases-eval-tasks", daemon=True)
            self._worker.start()

    @property
    def client(self) -> EvalPlatform | None:
        with self._client_lock:
            return self._client

    def client_for(self, endpoint: str) -> EvalPlatform | None:
        with self._client_lock:
            return self._clients.get(endpoint)

    def set_client(self, client: EvalPlatform | None, *, previous: dict[str, EvalPlatform] | None = None) -> None:
        """Use the new connection for submissions and keep serving jobs on their original endpoints."""
        with self._client_lock:
            clients = self._clients.copy() if previous is None else previous.copy()
            if client is not None:
                clients[client.base_url] = client
            self._clients, self._client = clients, client
        self._wake.set()

    def pending_endpoints(self) -> set[str]:
        with self._db() as db:
            return {row[0] for row in db.execute("""SELECT DISTINCT endpoint FROM jobs JOIN rounds ON job=jobs.id
                                                    WHERE rounds.due IS NOT NULL""")}

    def close(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._worker:
            self._worker.join()
            self._worker = None

    def _work(self) -> None:
        while not self._stop.is_set():
            try:
                if self.sync_once():
                    continue
            except Exception:
                _LOG.exception("Could not synchronize the eval task store")
            self._wake.wait(2)
            self._wake.clear()

    def submit(self, data: dict, *, request_id: str | None = None) -> str:
        """Commit before dispatch. Repeating the same request ID returns the original job."""
        client = self.client
        if client is None:
            raise EvalPlatformError("评测平台尚未连接。请先在门户保存连接设置。", status=503)
        job = uuid4().hex if request_id is None else request_id
        if not isinstance(job, str) or not re.fullmatch(r"[0-9a-f]{32}", job):
            raise EvalPlatformError("request_id 须为 32 位小写十六进制任务编号。")
        request = None
        if "program" in data:
            if data["program"] != "ases":
                raise EvalPlatformError("评测程序须选择 ASES 或平台上的已有程序。")
            if "version" in data or data.get("agent_engine") != "opencode":
                raise EvalPlatformError("评测 ASES 时须使用 OpenCode，程序版本由门户自动生成。")
            spec = client.submission({key: value for key, value in data.items() if key != "program"},
                                     version_required=False)
            request = json.dumps(data, sort_keys=True, ensure_ascii=False)
        else:
            spec = client.submission(data)
        with self._db() as db:
            # Serialize building and cleanup with job creation, including retries through another process.
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute("SELECT endpoint, spec, request FROM jobs WHERE id=?", (job,)).fetchone()
            if existing is not None:
                original = existing["request"] if existing["request"] is not None else existing["spec"]
                received = request if request is not None else json.dumps(spec, sort_keys=True, ensure_ascii=False)
                if existing["endpoint"] != client.base_url or original != received:
                    raise EvalPlatformError("该 request_id 已用于其他任务参数。", status=409)
                return job
            package = None
            if request is not None:
                try:
                    package = agent_package.build(self._package_dir)
                except ValueError as exc:
                    raise EvalPlatformError(str(exc), status=422) from None
                except OSError:
                    raise EvalPlatformError("无法保存 ASES 打包文件。请检查任务目录的写入权限和磁盘空间。", status=500) from None
                spec["version"] = package.label
            now = time()
            encoded = json.dumps(spec, sort_keys=True, ensure_ascii=False)
            db.execute("""INSERT INTO jobs(id,endpoint,spec,created,request,package_file,package_sha256)
                          VALUES(?,?,?,?,?,?,?)""",
                       (job, client.base_url, encoded, now, request,
                        package.path.name if package else None, package.sha256 if package else None))
            phase, status = ("upload", "uploading") if package else ("queued", "queued")
            prefix = spec.get("label", "ases")
            db.executemany("INSERT INTO rounds(job,rep,label,phase,status,due) VALUES(?,?,?,?,?,?)",
                           [(job, rep, f"{prefix}-{job}-r{rep}", phase, status, now) for rep in spec["repeats"]])
            if package:
                self._clean_packages(db)
        self._wake.set()
        return job

    def _clean_packages(self, db: sqlite3.Connection) -> None:
        rows = db.execute("""SELECT package_file, MAX(due IS NOT NULL) AS pending
                             FROM jobs JOIN rounds ON job=jobs.id WHERE package_file IS NOT NULL GROUP BY package_file""")
        files = {row["package_file"]: row["pending"] for row in rows}
        for path in self._package_dir.glob("*"):
            if files.get(path.name) or (path.name not in files and not re.fullmatch(r"ases-agent-[0-9a-f]{12}", path.name)):
                continue
            try:
                path.unlink(missing_ok=True)
            except OSError:
                _LOG.warning("Could not remove unused ASES package %s", path.name)

    def sync_once(self) -> bool:
        """Advance one due round. Hosts may call this from their scheduler instead of start()."""
        with self._client_lock:
            clients = self._clients
        if not clients:
            return False
        placeholders = ",".join("?" for _ in clients)
        ticket = uuid4().hex
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            now = time()
            # A live upload claim also covers other rounds using the same package on this endpoint.
            row = db.execute(f"""SELECT rounds.*, jobs.spec, jobs.endpoint, jobs.package_file, jobs.package_sha256
                                 FROM rounds JOIN jobs ON rounds.job=jobs.id
                                 WHERE rounds.due<=? AND jobs.endpoint IN ({placeholders})
                                   AND (rounds.phase!='upload' OR NOT EXISTS (
                                       SELECT 1 FROM rounds AS claimed JOIN jobs AS owner ON claimed.job=owner.id
                                       WHERE claimed.phase='upload' AND claimed.ticket IS NOT NULL AND claimed.due>?
                                         AND owner.endpoint=jobs.endpoint AND owner.package_sha256=jobs.package_sha256
                                   )) ORDER BY rounds.due LIMIT 1""", (now, *clients, now)).fetchone()
            if row is None:
                return False
            # Run dispatches switch to confirmation before POST. Uploads can resume after the lease expires.
            lease = _UPLOAD_LEASE if row["phase"] == "upload" else _CLAIM_LEASE
            db.execute("""UPDATE rounds SET ticket=?, due=?, phase=CASE WHEN phase='queued'
                          THEN 'confirm' ELSE phase END WHERE job=? AND rep=?""",
                       (ticket, now + lease, row["job"], row["rep"]))
        updates = {"due": time() + _POLL, "error": ""}
        try:
            updates.update(self._advance(row, clients[row["endpoint"]]))
        except EvalPlatformError as exc:
            updates.update(error=str(exc), due=time() + 30)
            rejected = exc.status is not None and 400 <= exc.status < 500
            if row["phase"] == "queued":
                if exc.unsent or exc.status in {408, 429}:
                    # The platform provably did not create a run, so the next pass may POST again.
                    updates["phase"] = "queued"
                elif rejected:
                    updates.update(phase="rejected", status="failed", finished=time(), due=None)
            elif row["phase"] == "upload" and rejected and exc.status not in {408, 409, 429}:
                updates.update(phase="rejected", status="failed", finished=time(), due=None)
        with self._db() as db:
            fields = ", ".join(f"{name}=?" for name in updates)
            db.execute(f"UPDATE rounds SET {fields}, ticket=NULL WHERE job=? AND rep=? AND ticket=?",
                       (*updates.values(), row["job"], row["rep"], ticket))
        return True

    def _upload(self, client: EvalPlatform, package: agent_package.AgentPackage) -> None:
        with self._db() as db:
            known = db.execute("SELECT version_ref FROM confirmed_uploads WHERE endpoint=? AND sha256=?",
                               (client.base_url, package.sha256)).fetchone()
        ref = ensure_version(client, package, confirmed_ref=known[0] if known else None)
        with self._db() as db:
            db.execute("""INSERT INTO confirmed_uploads(endpoint,sha256,version_ref) VALUES(?,?,?)
                          ON CONFLICT(endpoint,sha256) DO UPDATE SET version_ref=excluded.version_ref""",
                       (client.base_url, package.sha256, ref))

    def _advance(self, row: sqlite3.Row, client: EvalPlatform) -> dict:
        if row["phase"] == "upload":
            package = agent_package.AgentPackage(self._package_dir / row["package_file"], row["package_sha256"])
            self._upload(client, package)
            return {"phase": "queued", "status": "queued", "due": time()}
        spec = json.loads(row["spec"])
        if row["phase"] == "queued":
            receipt = client.submit({**spec, "repeats": [row["rep"]], "label": row["label"]})
            eid = receipt.get("evaluation_id")
            return {"registration": receipt.get("id"), "evaluation": eid, "phase": "active" if eid else "confirm",
                    "status": receipt.get("status") or "queued", "due": time()}
        if row["phase"] == "confirm":
            page = row["page"]
            registration = row["registration"]
            if registration is not None and page == 1:
                # Current runners accept the receipt id directly. Older deployments give
                # registrations and evaluations separate id spaces, which can overlap.
                try:
                    detail = client.run(registration)
                except EvalPlatformError as exc:
                    if exc.http_status not in {404, 422}:
                        raise
                else:
                    eid = detail.get("evaluation_id", registration)
                    if detail.get("label") == row["label"] and type(eid) is int and 0 < eid < 2**63:
                        return {"evaluation": eid, "phase": "active", "due": time(), "waiting": None}
            rows = client.runs(suite=spec["eval_set"], page=page)
            for run in rows:
                matches = (run.get("id") == row["registration"] if row["registration"] is not None
                           else run.get("label") == row["label"])
                eid = run.get("evaluation_id", run.get("id"))
                if matches and type(eid) is int and 0 < eid < 2**63:
                    return {"registration": run.get("id"), "evaluation": eid, "phase": "active", "due": time(),
                            "page": 1, "waiting": None}
            message = "正在核对派发记录，等待平台返回评测编号。"
            if len(rows) == RUNS_PAGE_SIZE:
                return {"page": page + 1, "due": time() + 1, "error": message}
            waiting = row["waiting"] or time()
            if time() - waiting >= _CONFIRM_TIMEOUT:
                record = f"登记号 {row['registration']}" if row["registration"] is not None else f"标签 {row['label']}"
                return {"phase": "unconfirmed", "status": "failed", "finished": time(), "due": None, "page": 1,
                        "waiting": None, "error": f"平台运行记录中找不到{record} 的运行。为避免重复评测，ASES 不会自动重发。"
                                                  "请在平台核对；确认没有这条运行后重新下发。"}
            return {"page": 1, "due": time() + 15, "waiting": waiting, "error": message}
        eid = row["evaluation"]
        detail = client.run(eid)
        status = detail.get("status")
        if not isinstance(status, str) or not status:
            raise EvalPlatformError("运行详情缺少状态，稍后重新读取。")
        encoded = json.dumps(detail, ensure_ascii=False)
        terminal = status in _FINAL or status == "agent_done" and not spec.get("start_judge", True)
        if (not terminal and encoded == row["detail"] and row["synced"] is not None
                and time() - row["synced"] < _REFRESH):
            return {"error": row["error"]}  # nothing new to fetch; keep any pending warning visible
        updates = {"detail": encoded, "status": status}
        try:
            updates.update(events=json.dumps(client.events(eid), ensure_ascii=False), events_error="")
        except EvalPlatformError as exc:
            updates["events_error"] = str(exc)
        try:
            attempts = client.attempts(eid)
        except EvalPlatformError as exc:
            return {**updates, "error": str(exc), "due": time() + 30}
        updates.update(attempts=json.dumps(attempts, ensure_ascii=False), synced=time())
        if terminal:
            expected, chosen = detail.get("task_count"), len(spec.get("tasks", []))
            if chosen:  # task_count may describe the whole set rather than the chosen subset
                expected = min(expected, chosen) if type(expected) is int else chosen
            elif type(expected) is not int:
                expected = 1
            if status == "done" and len(attempts) < expected:
                waiting = row["waiting"] or time()
                if time() - waiting < _LATE_RESULTS_TIMEOUT:
                    return {**updates, "waiting": waiting, "due": time() + 15,
                            "error": f"平台已结束，正在等待逐题结果写入（已收到 {len(attempts)}/{expected} 题）。"}
                updates["error"] = f"平台已结束，但只返回了 {len(attempts)}/{expected} 题的逐题结果。缺少的题请在平台核对。"
            updates.update(phase="complete", finished=time(), due=None, waiting=None)
        return updates

    @staticmethod
    def _summary(job: sqlite3.Row, rounds: list[sqlite3.Row]) -> dict:
        spec = json.loads(job["spec"])
        finished = all(r["phase"] in _ENDED for r in rounds)
        statuses = {r["status"] for r in rounds}
        if finished:
            status = statuses.pop() if len(statuses) == 1 else "partial"
        elif any(r["phase"] == "upload" for r in rounds):
            status = "uploading"
        elif any(r["phase"] == "confirm" for r in rounds):
            status = "confirming"
        elif statuses == {"queued"}:
            status = "queued"
        elif statuses <= _FINAL:
            status = "collecting"
        else:
            status = "judging" if "judging" in statuses else "running"
        version = f"ASES（{spec['version']}）" if job["package_sha256"] else spec["version"]
        return {"id": job["id"], "kind": "eval", "title": spec.get("label") or " · ".join((spec["eval_set"], version, spec["model"])),
                "created_at": job["created"], "finished_at": max(r["finished"] for r in rounds) if finished else None,
                "status": status}

    def history(self) -> list[dict]:
        with self._db() as db:
            db.execute("BEGIN")
            grouped = defaultdict(list)
            for row in db.execute("SELECT job, phase, status, finished FROM rounds"):
                grouped[row["job"]].append(row)
            jobs = db.execute("SELECT * FROM jobs ORDER BY created DESC")
            return [self._summary(job, grouped[job["id"]]) for job in jobs]

    def get(self, job_id: str) -> dict:
        with self._db() as db:
            db.execute("BEGIN")
            job = db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            if job is None:
                raise FileNotFoundError(job_id)
            rounds = list(db.execute("SELECT * FROM rounds WHERE job=? ORDER BY rep", (job_id,)))
        result = self._summary(job, rounds)
        result["spec"] = json.loads(job["spec"])
        if job["package_sha256"] is not None:
            result["spec"].update(program="ases", sha256=job["package_sha256"])
        with self._client_lock:
            result["can_sync"] = job["endpoint"] in self._clients
        result["rounds"] = [{"rep": r["rep"], "label": r["label"], "status": r["status"], "phase": r["phase"],
                             "registration_id": r["registration"], "evaluation_id": r["evaluation"],
                             "synced_at": r["synced"], "error": r["error"], "events_error": r["events_error"],
                             "run": json.loads(r["detail"]), "attempts": json.loads(r["attempts"]),
                             "events": json.loads(r["events"])} for r in rounds]
        return result
