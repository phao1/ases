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
from threading import Event, Thread
from time import time
from uuid import uuid4

from ases.eval_platform import RUNS_PAGE_SIZE, EvalPlatform, EvalPlatformError

_LOG = logging.getLogger(__name__)
_FINAL = {"done", "partial", "failed", "aborted"}


class EvalTasks:
    """One instance per host service. The database survives shutdown and platform outages."""

    def __init__(self, database: Path, client: EvalPlatform | None) -> None:
        self.database, self.client = database, client
        self._wake, self._stop = Event(), Event()
        self._worker: Thread | None = None
        with self._db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS jobs (
                    id TEXT PRIMARY KEY, endpoint TEXT NOT NULL, spec TEXT NOT NULL, created REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS rounds (
                    job TEXT NOT NULL, rep INTEGER NOT NULL, label TEXT NOT NULL, phase TEXT NOT NULL,
                    due REAL, ticket TEXT, registration INTEGER, evaluation INTEGER, page INTEGER DEFAULT 1,
                    status TEXT NOT NULL, detail TEXT DEFAULT '{}', attempts TEXT DEFAULT '[]',
                    events TEXT DEFAULT '[]', error TEXT DEFAULT '', events_error TEXT DEFAULT '',
                    synced REAL, finished REAL, PRIMARY KEY (job, rep)
                );
                CREATE INDEX IF NOT EXISTS eval_due ON rounds(due);
            """)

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
        if self.client is not None and self._worker is None:
            self._stop.clear()
            self._worker = Thread(target=self._work, name="ases-eval-tasks", daemon=True)
            self._worker.start()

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
        if self.client is None:
            raise EvalPlatformError("请在任务服务配置 ASES_EVAL_BASE_URL。", status=503)
        spec = self.client.submission(data)
        job = uuid4().hex if request_id is None else request_id
        if not isinstance(job, str) or not re.fullmatch(r"[0-9a-f]{32}", job):
            raise EvalPlatformError("request_id 须为 32 位小写十六进制任务编号。")
        encoded = json.dumps(spec, sort_keys=True, ensure_ascii=False)
        now = time()
        with self._db() as db:
            inserted = db.execute("INSERT OR IGNORE INTO jobs(id,endpoint,spec,created) VALUES(?,?,?,?)",
                                  (job, self.client.base_url, encoded, now)).rowcount
            if not inserted:
                existing = db.execute("SELECT endpoint, spec FROM jobs WHERE id=?", (job,)).fetchone()
                if tuple(existing) != (self.client.base_url, encoded):
                    raise EvalPlatformError("该 request_id 已用于其他任务参数。", status=409)
                return job
            prefix = spec.get("label", "ases")
            db.executemany("INSERT INTO rounds(job,rep,label,phase,status,due) VALUES(?,?,?,'queued','queued',?)",
                           [(job, rep, f"{prefix}-{job}-r{rep}", now) for rep in spec["repeats"]])
        self._wake.set()
        return job

    def sync_once(self) -> bool:
        """Advance one due round. Hosts may call this from their scheduler instead of start()."""
        if self.client is None:
            return False
        ticket = uuid4().hex
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("""SELECT rounds.*, jobs.spec FROM rounds JOIN jobs ON job=jobs.id
                                WHERE due<=? AND endpoint=? ORDER BY due LIMIT 1""",
                             (time(), self.client.base_url)).fetchone()
            if row is None:
                return False
            # A crash after this commit can only trigger a lookup, never a second POST.
            db.execute("""UPDATE rounds SET ticket=?, due=?, phase=CASE WHEN phase='queued'
                          THEN 'confirm' ELSE phase END WHERE job=? AND rep=?""",
                       (ticket, time() + 120, row["job"], row["rep"]))
        updates = {"due": time() + 8, "error": ""}
        try:
            updates.update(self._advance(row, self.client))
        except EvalPlatformError as exc:
            updates.update(error=str(exc), due=time() + 30)
            if row["phase"] == "queued" and exc.status and 400 <= exc.status < 500 and exc.status != 408:
                updates.update(phase="rejected", status="failed", finished=time(), due=None)
        with self._db() as db:
            fields = ", ".join(f"{name}=?" for name in updates)
            db.execute(f"UPDATE rounds SET {fields} WHERE job=? AND rep=? AND ticket=?",
                       (*updates.values(), row["job"], row["rep"], ticket))
        return True

    def _advance(self, row: sqlite3.Row, client: EvalPlatform) -> dict:
        spec = json.loads(row["spec"])
        if row["phase"] == "queued":
            receipt = client.submit({**spec, "repeats": [row["rep"]], "label": row["label"]})
            eid = receipt.get("evaluation_id")
            return {"registration": receipt.get("id"), "evaluation": eid, "phase": "active" if eid else "confirm",
                    "status": receipt.get("status") or "queued", "due": time()}
        if row["phase"] == "confirm":
            page = row["page"]
            rows = client.runs(suite=spec["eval_set"], page=page)
            for run in rows:
                matches = (run.get("id") == row["registration"] if row["registration"] is not None
                           else run.get("label") == row["label"])
                eid = run.get("evaluation_id")
                if matches and type(eid) is int and 0 < eid < 2**63:
                    return {"registration": run.get("id"), "evaluation": eid, "phase": "active", "due": time()}
            next_page = len(rows) == RUNS_PAGE_SIZE
            return {"page": page + 1 if next_page else 1, "due": time() + (1 if next_page else 15),
                    "error": "等待平台返回可查询的 evaluation_id，正在按派发记录核对。"}
        eid = row["evaluation"]
        detail = client.run(eid)
        status = detail.get("status")
        if not isinstance(status, str) or not status:
            raise EvalPlatformError("运行详情缺少 status，稍后重新读取。")
        updates = {"detail": json.dumps(detail, ensure_ascii=False), "status": status}
        try:
            updates.update(events=json.dumps(client.events(eid), ensure_ascii=False), events_error="")
        except EvalPlatformError as exc:
            updates["events_error"] = str(exc)
        try:
            attempts = client.attempts(eid)
        except EvalPlatformError as exc:
            return {**updates, "error": str(exc), "due": time() + 30}
        updates.update(attempts=json.dumps(attempts, ensure_ascii=False), synced=time())
        terminal = status in _FINAL or status == "agent_done" and not spec.get("start_judge", True)
        if terminal:
            expected = detail.get("task_count")
            if type(expected) is not int:
                expected = len(spec.get("tasks", [])) or 1
            if status == "done" and len(attempts) < expected:
                updates.update(error="平台已结束，正在等待逐题结果写入。", due=time() + 15)
            else:
                updates.update(phase="complete", finished=time(), due=None)
        return updates

    @staticmethod
    def _summary(job: sqlite3.Row, rounds: list[sqlite3.Row]) -> dict:
        spec = json.loads(job["spec"])
        finished = all(r["phase"] in {"complete", "rejected"} for r in rounds)
        statuses = {r["status"] for r in rounds}
        if finished:
            status = statuses.pop() if len(statuses) == 1 else "partial"
        elif any(r["phase"] == "confirm" for r in rounds):
            status = "confirming"
        elif statuses == {"queued"}:
            status = "queued"
        elif statuses <= _FINAL:
            status = "collecting"
        else:
            status = "judging" if "judging" in statuses else "running"
        return {"id": job["id"], "kind": "eval", "title": spec.get("label") or spec["eval_set"],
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
        result["can_sync"] = self.client is not None and self.client.base_url == job["endpoint"]
        result["rounds"] = [{"rep": r["rep"], "label": r["label"], "status": r["status"], "phase": r["phase"],
                             "registration_id": r["registration"], "evaluation_id": r["evaluation"],
                             "synced_at": r["synced"], "error": r["error"], "events_error": r["events_error"],
                             "run": json.loads(r["detail"]), "attempts": json.loads(r["attempts"]),
                             "events": json.loads(r["events"])} for r in rounds]
        return result
