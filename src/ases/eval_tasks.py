"""Durable task dispatch and result collection for hosts embedding the eval platform."""

from __future__ import annotations

import json
import logging
import re
import sqlite3
from collections import defaultdict
from collections.abc import Iterator
from contextlib import contextmanager
from hashlib import file_digest
from pathlib import Path
from threading import Event, Lock, Thread
from time import time
from uuid import NAMESPACE_URL, uuid4, uuid5

from ases import abilities, agent_package, eval_ablation, eval_controller, eval_diagnosis, eval_experiments
from ases import eval_batch, eval_dispatch, eval_holdout, eval_metrics, eval_observability
from ases.eval_platform import EVENTS_LIMIT, RUNS_PAGE_SIZE, EvalPlatform, EvalPlatformError, public_message
from ases.eval_delivery import matching_binary, progress_signature, runner_fault, used_local_binary
from ases.eval_program import RegistrationRequired, ensure_version, inspect_label, missing_cli_rejection

_LOG = logging.getLogger(__name__)
_FINAL = {"done", "partial", "failed", "aborted"}
_ENDED = {"complete", "rejected", "unconfirmed", "ambiguous"}
_POLL = 15  # seconds between run-detail reads while a round is active
_REFRESH = 60  # re-read attempts and events at least this often, or whenever the run detail changes
_CONFIRM_TIMEOUT = 15 * 60  # full scans of the run list without a match before a dispatch is declared lost
_LATE_RESULTS_TIMEOUT = 10 * 60  # how long a finished run may keep missing per-task results
_CLAIM_LEASE = 120
_UPLOAD_LEASE = 900
_TRACE_RETRY = (60, 120, 240, 480)
_QUICK_TRACE_RETRY = (15, 25, 35, 45)
_INCOMPLETE_EVENTS = "平台事件已达返回上限，无法核实是否回退到本地程序。"


def _quick(row: sqlite3.Row) -> bool:
    return bool(row["group_spec"] and json.loads(row["group_spec"]).get("experiment", {}).get("key") == "quick")


def _batch(row: sqlite3.Row) -> bool:
    return row["build_sha256"] is not None


def _unsubmitted_upload(state: dict) -> bool:
    """A legacy retry could itself stop before its first POST to the run endpoint."""
    return bool(not state.get("controller_status") and state.get("blocked") and state.get("version_id") and state.get("implicit_kind")
                and state.get("slot") == "missing" and state.get("hash_matches") and matching_binary(state)
                and not state.get("version_conflict") and not state.get("size_conflict")
                and not state.get("sync_retry") and not state.get("guarded_submit") and "theseus_sync" not in state
                and (state.get("source") == "preflight" or state.get("source") == "upload"
                     and state.get("receipt_hash") is True and state.get("receipt_slot") == "unknown"))


def _needs_backend(state: dict) -> bool:
    rejected = state.get("guard_rejected") and (state.get("sync_retry") or state.get("submit_only")
                                               or state.get("controller_status") in ("verified", "repaired"))
    return bool((rejected or state.get("controller_status") == "failed") and state.get("blocked")
                and state.get("hash_matches") and not state.get("version_conflict") and not state.get("size_conflict")
                and type(state.get("version_id")) is int and state["version_id"] > 0
                and type(state.get("size")) is int and state["size"] == state.get("expected_size") and state["size"] > 0
                and state.get("inventory", {}).get("version_view") and matching_binary(state))


def _encode(data: object) -> str:
    return json.dumps(data, sort_keys=True, ensure_ascii=False)


def _confirm_round(row: sqlite3.Row, client: EvalPlatform, suite: str) -> dict:
    """Keep the candidate across page leases. Only a completed scan proves uniqueness."""
    page, registration = row["page"], row["registration"]
    if registration is not None and page == 1:
        # Some deployments allow a POST receipt ID to address the detail endpoint.
        # Only accept that direct lookup if the unique round label agrees.
        try:
            detail = client.run(registration)
        except EvalPlatformError as exc:
            if (exc.http_status or exc.status) not in {404, 422}:
                raise
        else:
            eid = detail.get("evaluation_id", registration)
            if detail.get("label") == row["label"] and type(eid) is int and 0 < eid < 2**63:
                return {"evaluation": eid, "phase": "active", "due": time(), "waiting": None}

    rows = client.runs(suite=eval_holdout.platform_suite(suite), page=page)
    candidate = json.loads(row["candidate"]) if row["candidate"] else None
    reset = {"page": 1, "candidate": None, "waiting": None}
    for run in rows:
        if run.get("label") != row["label"]:
            continue
        if candidate is not None:
            return {**reset, "phase": "ambiguous", "status": "failed", "finished": time(), "due": None,
                    "error": "平台有多条同标签运行，无法唯一确认本次作答。请在平台核对，ASES 不会自动重发。"}
        # A list row's id is a registration, never evidence of an evaluation ID.
        candidate = {k: n for k in ("id", "evaluation_id")
                     if type(n := run.get(k)) is int and 0 < n < 2**63}
    message = "正在核对派发记录，等待平台返回评测编号。"
    if len(rows) >= RUNS_PAGE_SIZE:
        return {"page": page + 1, "candidate": _encode(candidate), "due": time() + 1, "error": message}
    if candidate and candidate.get("evaluation_id") and (registration is None or candidate.get("id") == registration):
        return {**reset, "registration": candidate.get("id"), "evaluation": candidate["evaluation_id"],
                "phase": "active", "due": time()}
    waiting = row["waiting"] if row["waiting"] is not None else time()
    if time() - waiting >= _CONFIRM_TIMEOUT:
        record = "本次提交" if _batch(row) else f"标签 {row['label']}"
        return {**reset, "phase": "unconfirmed", "status": "failed", "finished": time(), "due": None,
                "waiting": waiting, "error": f"未能确认{record}的评测编号。请在平台核对，ASES 不会自动重发。"}
    return {**reset, "due": time() + _POLL, "waiting": waiting, "error": message}


def _missing_results(row: sqlite3.Row, message: str) -> dict:
    waiting = row["waiting"] if row["waiting"] is not None else time()
    if time() - waiting >= (90 if _quick(row) or _batch(row) else _LATE_RESULTS_TIMEOUT):
        return {"phase": "complete", "status": "failed", "finished": time(), "due": None,
                "error": f"平台持续未返回{message}，无法核实本次作答。"}
    return {"waiting": waiting, "due": time() + _POLL, "error": f"等待平台返回{message}。"}


def _attach_readbacks(rounds: list[dict], records: dict) -> None:
    """Include diagnostic evidence even for NULL summaries. Never expose tool payloads."""
    for row in rounds:
        row["reads"] = []
        if row["runner_fault"] and used_local_binary(row["events"]):
            row["delivery"]["local_binary"] = True
        for attempt in row["attempts"]:
            aid = eval_observability.attempt_id(attempt)
            if aid is None or eval_observability._flag(attempt.get("historical")):
                continue
            saved = records.get((row["rep"], aid))
            check = {"attempt": aid, "platform_passed": eval_metrics.graded_result(attempt), "code": "not_collected"}
            if saved is not None:
                summary = json.loads(saved["summary"] or "{}")
                check.update(json.loads(saved["readback"] or "{}"), failures=saved["failures"], pending=saved["due"] is not None)
                if check["code"] == "not_collected" and saved["failures"]:
                    check["code"] = "legacy_unknown"
                if summary and not check.get("previous_only") and not check.get("manual"):
                    check["code"] = "parsed" if summary.get("ases") else "no_ases"
                    check.update(eval_metrics.execution_evidence(summary))
            row["reads"].append(check)


def _enabled(value: object) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise EvalPlatformError("能力设置必须是列表。")
    try:
        return abilities.validate(value)
    except ValueError as exc:
        raise EvalPlatformError(str(exc)) from None


def _existing_program(data: dict, client: EvalPlatform) -> dict:
    spec = client.submission(data)
    if agent_package.is_package_label(spec["version"]):
        raise EvalPlatformError("所选版本是 ASES 程序包，请选择其他平台程序，或改为评测 ASES。")
    return spec


def _submission(data: dict, client: EvalPlatform) -> tuple[list[tuple[dict, tuple[str, ...] | None]], dict | None]:
    if data.keys() == {"experiment", "digest"}:
        plan = eval_experiments.preview(client, data["experiment"])
        if data["digest"] != plan["digest"]:
            raise EvalPlatformError("题单、模型或实验设置已变化，请刷新预览后再启动。", status=409)
        if plan["blocked"]:
            raise EvalPlatformError(plan["blocked"])
        shared = client.submission({"eval_set": plan["eval_set"], "model": plan["model"], "agent_engine": "opencode",
                                    "tasks": plan["tasks"], "repeats": plan["repeats"], "start_judge": True,
                                    "kind": "tuning", "label": "ases-" + plan["key"]}, version_required=False)
        members = [({**shared, "variant": arm["variant"]}, tuple(arm["abilities"])) for arm in plan["arms"]]
        return members, {**shared, "experiment": plan, "label": f"{plan['title']} · {plan['eval_set']} · {plan['model']}"}
    if data.get("program") != "ases":
        if data.keys() & {"program", "arms", "abilities"}:
            raise EvalPlatformError("只有评测 ASES 时才能选择能力或创建消融对比。")
        return [(_existing_program(data, client), None)], None
    if "version" in data or data.get("agent_engine", "opencode") != "opencode":
        raise EvalPlatformError("评测 ASES 时使用 OpenCode，程序版本由门户自动生成。")
    base = {key: value for key, value in data.items() if key not in {"program", "abilities", "arms"}}
    shared = client.submission({"agent_engine": "opencode", **base}, version_required=False)
    if "arms" not in data:
        return [(shared, _enabled(data["abilities"]) if "abilities" in data else abilities.ALL)], None
    arms = data["arms"]
    if "abilities" in data or not isinstance(arms, list) or not 2 <= len(arms) <= 12:
        raise EvalPlatformError("消融对比需要填写 2 至 12 组，请在各组内选择能力或平台版本。")
    shared.pop("variant", None)
    members, distinct = [], set()
    for arm in arms:
        if isinstance(arm, dict) and arm.keys() == {"abilities"}:
            selected = _enabled(arm["abilities"])
            spec = {**shared, "variant": "new"}
            key = ("ases", selected)
        elif isinstance(arm, dict) and arm.keys() == {"version", "agent_engine"}:
            selected = None
            spec = _existing_program({**shared, **arm, "variant": "baseline"}, client)
            key = (spec["agent_engine"], spec["version"])
        else:
            raise EvalPlatformError("每组请选择一套 ASES 能力，或填写平台版本及其运行方式。")
        if key in distinct:
            raise EvalPlatformError("消融对比的各组设置必须不同。")
        distinct.add(key)
        if spec["agent_engine"] == "claude-code":
            spec["model"] = spec["model"].removeprefix("myai/")
        members.append((spec, selected))
    return members, shared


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
        self._reviewer: Thread | None = None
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
                CREATE TABLE IF NOT EXISTS ablation_groups (
                    id TEXT PRIMARY KEY, endpoint TEXT NOT NULL, spec TEXT NOT NULL, created REAL NOT NULL,
                    request TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS traces (
                    job TEXT NOT NULL, rep INTEGER NOT NULL, attempt TEXT NOT NULL, summary TEXT,
                    due REAL, ticket TEXT, failures INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (job, rep, attempt)
                );
                CREATE INDEX IF NOT EXISTS eval_trace_due ON traces(due);
                CREATE TABLE IF NOT EXISTS experiment_reviews (
                    group_id TEXT PRIMARY KEY, state TEXT NOT NULL DEFAULT 'waiting', ticket TEXT, report TEXT,
                    analysis_model TEXT
                );
                CREATE TABLE IF NOT EXISTS confirmed_uploads (
                    endpoint TEXT NOT NULL, sha256 TEXT NOT NULL, version_ref TEXT NOT NULL,
                    PRIMARY KEY (endpoint, sha256)
                );
            """)
            db.execute("BEGIN IMMEDIATE")
            if "analysis_model" not in {col[1] for col in db.execute("PRAGMA table_info(experiment_reviews)")}:
                # NULL keeps the frozen plan, an empty string asks InferHub to select automatically.
                db.execute("ALTER TABLE experiment_reviews ADD COLUMN analysis_model TEXT")
            if "synced" not in {col[1] for col in db.execute("PRAGMA table_info(confirmed_uploads)")}:
                db.execute("ALTER TABLE confirmed_uploads ADD COLUMN synced INTEGER DEFAULT 0")
            if "readback" not in {col[1] for col in db.execute("PRAGMA table_info(traces)")}:
                db.execute("ALTER TABLE traces ADD COLUMN readback TEXT DEFAULT '{}'")
            round_columns = {column[1] for column in db.execute("PRAGMA table_info(rounds)")}
            if "candidate" not in round_columns:
                db.execute("ALTER TABLE rounds ADD COLUMN candidate TEXT")
                db.execute("UPDATE rounds SET page=1 WHERE phase='confirm'")
            for column, kind in (("waiting", "REAL"), ("abort_attempted", "INTEGER"), ("abort_error", "TEXT"),
                                 ("delivery", "TEXT DEFAULT '{}'"), ("runner_fault", "TEXT DEFAULT ''"),
                                 ("progress_at", "REAL"), ("build_sha256", "TEXT"), ("retries", "INTEGER DEFAULT 0"),
                                 ("checked_at", "REAL"), ("log_bytes", "INTEGER"), ("progress_kind", "TEXT"),
                                 ("refresh_requested", "INTEGER NOT NULL DEFAULT 0")):
                if column not in round_columns:
                    db.execute(f"ALTER TABLE rounds ADD COLUMN {column} {kind}")
            job_columns = {column[1] for column in db.execute("PRAGMA table_info(jobs)")}
            for column, kind in (("request", "TEXT"), ("package_file", "TEXT"), ("package_sha256", "TEXT"),
                                 ("group_id", "TEXT"), ("arm_index", "INTEGER"), ("abilities", "TEXT"),
                                 ("stop_requested", "REAL"), ("authorized_suite", "TEXT")):
                if column not in job_columns:
                    db.execute(f"ALTER TABLE jobs ADD COLUMN {column} {kind}")
            db.execute("CREATE INDEX IF NOT EXISTS eval_members ON jobs(group_id,arm_index)")
            if "runner_fault" not in round_columns:
                # Older installations may already have the decisive event, even after server log rotation.
                for old in db.execute("""SELECT job,rep,events,endpoint,package_sha256,build_sha256 FROM rounds
                                         JOIN jobs ON jobs.id=rounds.job
                                         WHERE package_sha256 IS NOT NULL AND events!='[]'""").fetchall():
                    if reason := runner_fault(json.loads(old["events"])):
                        db.execute("UPDATE rounds SET runner_fault=? WHERE job=? AND rep=?",
                                   (reason, old["job"], old["rep"]))
                        self._reject_cached_upload(db, old)

    @contextmanager
    def _db(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.database, timeout=60)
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
                db.execute("UPDATE traces SET due=?, ticket=NULL WHERE ticket IS NOT NULL", (time(),))
                db.execute("UPDATE experiment_reviews SET state='waiting', ticket=NULL WHERE state='running'")
            self._stop.clear()
            self._worker = Thread(target=self._work, name="ases-eval-tasks", daemon=True)
            self._worker.start()
            self._reviewer = Thread(target=self._review, name="ases-eval-reviews", daemon=True)
            self._reviewer.start()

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

    def pending_endpoints(self, *, include_finished: bool = False) -> set[str]:
        with self._db() as db:
            return {row[0] for row in db.execute("""SELECT DISTINCT endpoint FROM jobs JOIN rounds ON rounds.job=jobs.id
                       WHERE rounds.due IS NOT NULL OR (? AND rounds.evaluation IS NOT NULL)
                       OR group_id IN (SELECT group_id FROM experiment_reviews WHERE state IN ('waiting','running'))
                       OR EXISTS (SELECT 1 FROM traces WHERE traces.job=jobs.id AND traces.due IS NOT NULL)""",
                                                 (include_finished,))}

    def close(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._worker:
            self._worker.join()
            self._worker = None
        if self._reviewer:
            self._reviewer.join(timeout=2)
            self._reviewer = None

    def _work(self) -> None:
        while not self._stop.is_set():
            try:
                if self.sync_once():
                    continue
            except Exception:
                _LOG.exception("Could not synchronize the eval task store")
            self._wake.wait(2)
            self._wake.clear()

    def retry_pair(self, source: str, *, after_repair: bool = False) -> str:
        """Make at most one new experiment from an undelivered pair, never mutate the original."""
        with self._db() as db:
            group = db.execute("SELECT endpoint,request FROM ablation_groups WHERE id=?", (source,)).fetchone()
        if not group or not self.client or self.client.base_url != group["endpoint"]:
            raise EvalPlatformError("请先连接原任务使用的评测平台。", status=409)
        data = json.loads(group["request"])
        if data.get("experiment", {}).get("key") != "smoke" or data["experiment"].get("batch"):
            raise EvalPlatformError("只支持重新提交两组均未下发的原单题联调。", status=409)
        # A previous client could create a retry group but never try to submit
        # either arm. Preserve its own idempotency key, not the parent's.
        data.pop("retry_of", None)
        request_id = uuid5(NAMESPACE_URL, "ases:retry-pair:" + source).hex
        return self.submit(data, request_id=request_id, retry_of=source, after_repair=after_repair)

    def repair_manifest(self, source: str) -> tuple[tuple[int, int, str], ...]:
        """Only emit immutable Web metadata for an unsubmitted, recoverable pair."""
        with self._db() as db:
            group = db.execute("SELECT endpoint,request FROM ablation_groups WHERE id=?", (source,)).fetchone()
            if not group or json.loads(group["request"]).get("experiment", {}).get("key") != "smoke":
                raise EvalPlatformError("仅支持两组缺包的单题联调。", status=409)
            packages, states = self._saved_pair(db, source, group["endpoint"], after_repair=True)
        return tuple((s["version_id"], s["size"], p.sha256) for p, s in zip(packages, states, strict=True))

    def _saved_pair(self, db: sqlite3.Connection, source: str, endpoint: str, *, after_repair: bool
                    ) -> tuple[list[agent_package.AgentPackage], list[dict]]:
        rows = db.execute("""SELECT j.spec,j.package_file,j.package_sha256,r.phase,r.delivery,r.registration,r.evaluation
                             FROM jobs j JOIN rounds r ON j.id=r.job WHERE j.group_id=? AND j.endpoint=?
                             ORDER BY j.arm_index""", (source, endpoint)).fetchall()
        if len(rows) != 2:
            raise EvalPlatformError("原任务的组数或平台已变化，请重新新建单题联调。", status=409)
        packages, states = [], []
        for row in rows:
            state = json.loads(row["delivery"] or "{}")
            if (row["phase"] != "rejected" or row["registration"] or row["evaluation"]
                    or not (_needs_backend(state) if after_repair else _unsubmitted_upload(state))):
                raise EvalPlatformError("只支持两组均未接收且符合本次恢复条件的单题联调。", status=409)
            digest = row["package_sha256"] or ""
            if not re.fullmatch(r"[0-9a-f]{64}", digest):
                raise EvalPlatformError("找不到原程序的校验记录，请新建单题联调。", status=409)
            path = self._package_dir / f"ases-agent-{digest[:12]}"
            package = agent_package.AgentPackage(path, digest)
            try:
                if path.name != row["package_file"] or package.label != json.loads(row["spec"])["version"]:
                    raise ValueError
                # After external repair only the server copy is used. Local files
                # can have been cleaned and must never be re-uploaded here.
                if not after_repair:
                    if path.is_symlink() or not path.is_file():
                        raise ValueError
                    with path.open("rb") as stream:
                        if file_digest(stream, "sha256").hexdigest() != digest:
                            raise ValueError
            except (OSError, ValueError):
                raise EvalPlatformError("本机原程序已清理或校验失败。请返回「新建任务」启动单题联调。", status=409) from None
            packages.append(package)
            states.append(state)
        if after_repair and len({s["version_id"] for s in states}) != 2:
            raise EvalPlatformError("两组版本编号重复，已停止。", status=409)
        return packages, states

    def submit(self, data: dict, *, request_id: str | None = None, retry_of: str | None = None,
               after_repair: bool = False) -> str:
        """Commit before dispatch. Repeating the same request ID returns the original job."""
        client = self.client
        if client is None:
            raise EvalPlatformError("评测平台尚未连接。请先在门户保存连接设置。", status=503)
        job = uuid4().hex if request_id is None else request_id
        if not isinstance(job, str) or not re.fullmatch(r"[0-9a-f]{32}", job):
            raise EvalPlatformError("请求编号须由 32 位数字或小写字母 a 至 f 组成。")
        data = data.copy()
        unlock = eval_dispatch.Unlock.from_portal(data.pop("holdout", None))
        experiment = data.keys() == {"experiment", "digest"}
        split = data.get("eval_set") in (eval_holdout.DIAG, eval_holdout.HOLDOUT)
        request = _encode(data) if experiment or split or data.get("program") == "ases" else None
        if retry_of:
            request = _encode({**data, "retry_of": retry_of})
        if experiment:
            # A lost HTTP response must be recoverable even when the remote catalog has since changed.
            with self._db() as db:
                existing = db.execute("SELECT endpoint,request FROM ablation_groups WHERE id=?", (job,)).fetchone()
            if existing:
                if existing["request"] != request or existing["endpoint"] != client.base_url:
                    raise EvalPlatformError("该请求编号已用于其他任务设置。", status=409)
                return job
        members, shared = _submission(data, client)
        plan = (shared or {}).get("experiment")
        batch = bool(plan and plan.get("batch"))
        controller_pair = bool(not batch and plan and plan["key"] == "smoke" and eval_controller.enabled(client.base_url))
        with self._db() as db:
            # Serialize building and cleanup with job creation, including retries through another process.
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute("""SELECT endpoint, spec, request, group_id FROM jobs WHERE id=?
                                   UNION ALL SELECT endpoint, spec, request, NULL FROM ablation_groups WHERE id=?""",
                                  (job, job)).fetchone()
            if existing is not None:
                original = existing["request"] if existing["request"] is not None else existing["spec"]
                received = request if request is not None else _encode(members[0][0])
                if existing["group_id"] is not None or existing["endpoint"] != client.base_url or original != received:
                    raise EvalPlatformError("该请求编号已用于其他任务设置。", status=409)
                return job
            scope = shared if shared is not None else members[0][0]
            authorized_suite = eval_dispatch.authorize(client, scope, unlock)
            if scope.get("tasks"):
                for spec, _ in members:
                    spec["tasks"] = scope["tasks"]
            if retry_of:
                packages, states = self._saved_pair(db, retry_of, client.base_url, after_repair=after_repair)
            else:
                try:
                    packages = [self._build(selected, arm=plan["arms"][i]) if plan else
                                self._build(selected) if selected is not None else None
                                for i, (_, selected) in enumerate(members)]
                except EvalPlatformError:
                    self._clean_packages(db)
                    raise
            now = time()
            if shared is not None:
                db.execute("INSERT INTO ablation_groups(id,endpoint,spec,created,request) VALUES(?,?,?,?,?)",
                           (job, client.base_url, _encode(shared), now, request))
                if plan and not plan["formal"]:
                    db.execute("INSERT INTO experiment_reviews(group_id) VALUES(?)", (job,))
            for index, ((spec, selected), package) in enumerate(zip(members, packages, strict=True)):
                member_id = uuid4().hex if shared is not None else job
                if package is not None:
                    spec["version"] = package.label
                db.execute("""INSERT INTO jobs(id,endpoint,spec,created,request,package_file,package_sha256,
                                               group_id,arm_index,abilities,authorized_suite) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                           (member_id, client.base_url, _encode(spec), now, request if shared is None else None,
                            package.path.name if package else None, package.sha256 if package else None,
                            job if shared is not None else None, index if shared is not None else None,
                            _encode(selected) if selected is not None else None, authorized_suite))
                phase, status = ("upload", "uploading") if package else ("queued", "queued")
                prefix = spec.get("label", "ases")
                rounds = range(1, len(spec["tasks"]) * len(spec["repeats"]) + 1) if batch else spec["repeats"]
                # The first round stages one frozen program per arm. The normal
                # submission barrier keeps later cells queued until it has a receipt.
                db.executemany("INSERT INTO rounds(job,rep,label,phase,status,due,build_sha256) VALUES(?,?,?,?,?,?,?)",
                               [(member_id, rep, f"{prefix}-{member_id}-r{rep}",
                                 "queued" if batch and rep > 1 else phase, "queued" if batch and rep > 1 else status,
                                 now, package.sha256 if batch else None) for rep in rounds])
                saved = {"controller_pair": True} if controller_pair else {}
                if retry_of:
                    saved.update(original_version=True, version_id=states[index]["version_id"])
                    if after_repair:
                        saved.update(submit_only=True, expected_size=states[index]["size"])
                if saved:
                    db.execute("UPDATE rounds SET delivery=? WHERE job=?",
                               (_encode(saved), member_id))
            if any(packages):
                self._clean_packages(db)
            unlock.record()
        self._wake.set()
        return job

    def resume_batch(self, selection: dict) -> str:
        """Locate the latest matching frozen plan on this platform without refreshing the catalog."""
        client = self.client
        if client is None:
            raise EvalPlatformError("请先连接原评测平台。")
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            for row in db.execute("""SELECT id,spec,request FROM ablation_groups
                                   WHERE endpoint=? ORDER BY created DESC,rowid DESC""", (client.base_url,)):
                plan = json.loads(row["spec"]).get("experiment", {})
                if not plan.get("batch") or plan["key"] != selection["key"]:
                    continue
                original = json.loads(row["request"])["experiment"]
                if selection.get("model") and selection["model"].removeprefix("myai/") != plan["model"].removeprefix("myai/"):
                    continue
                if any(original.get(k) != v for k, v in selection.items() if k not in ("model", "batch", "max_retries")):
                    continue
                # Keep the expired deadline so a miss ends after one more read-only scan.
                recheck = db.execute("""UPDATE rounds SET phase='confirm',status='queued',page=1,candidate=NULL,
                                       due=?,waiting=COALESCE(waiting,finished-?),finished=NULL,error=''
                                       WHERE phase='unconfirmed' AND job IN (
                                           SELECT id FROM jobs WHERE group_id=? AND stop_requested IS NULL)""",
                                     (time(), _CONFIRM_TIMEOUT, row["id"]))
                db.execute("""UPDATE experiment_reviews SET state='waiting',report=NULL,ticket=NULL
                              WHERE group_id=? AND (state='running' OR (? AND state!='skipped'))""",
                           (row["id"], recheck.rowcount))
                return row["id"]
        raise EvalPlatformError("未找到与方案和平台匹配的批量任务，请核对任务目录和设置。")

    def _build(self, selected: tuple[str, ...], *, arm: dict | None = None) -> agent_package.AgentPackage:
        try:
            if arm:
                settings = {k: arm[k] for k in ("window", "opencode", "time_limit_s", "knockout") if k in arm}
                return agent_package.build(self._package_dir, abilities=selected, **settings)
            if selected == abilities.ALL:
                return agent_package.build(self._package_dir)
            return agent_package.build(self._package_dir, abilities=selected)
        except ValueError as exc:
            raise EvalPlatformError(str(exc), status=422) from None
        except OSError:
            raise EvalPlatformError("无法保存 ASES 打包文件。请检查任务目录的写入权限和磁盘空间。", status=500) from None

    def _clean_packages(self, db: sqlite3.Connection) -> None:
        rows = db.execute("""SELECT package_file, MAX(due IS NOT NULL OR build_sha256 IS NOT NULL) AS pending
                             FROM jobs JOIN rounds ON job=jobs.id WHERE package_file IS NOT NULL GROUP BY package_file""")
        files = {row["package_file"]: row["pending"] for row in rows}
        for row in db.execute("SELECT DISTINCT build_sha256 FROM rounds WHERE build_sha256 IS NOT NULL"):
            files["ases-agent-" + row[0][:12]] = True
        for path in self._package_dir.glob("*"):
            if files.get(path.name) or (path.name not in files and not re.fullmatch(r"ases-agent-[0-9a-f]{12}", path.name)):
                continue
            try:
                path.unlink(missing_ok=True)
            except OSError:
                _LOG.warning("Could not remove unused ASES package")

    def sync_once(self, group_id: str | None = None) -> bool:
        """Advance one due round, or fetch a trace when no round needs work."""
        with self._client_lock:
            clients = self._clients
        if not clients:
            return False
        placeholders = ",".join("?" for _ in clients)
        ticket = uuid4().hex
        pair = None
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            now = time()
            # A live upload claim also covers other rounds using the same package on this endpoint.
            row = db.execute(f"""SELECT rounds.*, jobs.spec, jobs.endpoint, jobs.package_file, jobs.package_sha256, jobs.group_id,
                                       jobs.stop_requested, jobs.authorized_suite, groups_.spec AS group_spec
                                 FROM rounds JOIN jobs ON rounds.job=jobs.id
                                 LEFT JOIN ablation_groups groups_ ON groups_.id=jobs.group_id
                                 WHERE rounds.due<=? AND jobs.endpoint IN ({placeholders})
                                   AND (? IS NULL OR jobs.group_id=?)
                                   AND (rounds.phase!='upload' OR NOT EXISTS (
                                       SELECT 1 FROM rounds AS claimed JOIN jobs AS owner ON claimed.job=owner.id
                                       WHERE claimed.phase='upload' AND claimed.ticket IS NOT NULL AND claimed.due>?
                                         AND owner.endpoint=jobs.endpoint AND owner.package_sha256=jobs.package_sha256
                                   ))
                                   AND (rounds.phase!='queued' OR jobs.group_id IS NULL OR NOT EXISTS (
                                       SELECT 1 FROM rounds AS prior JOIN jobs AS arm ON prior.job=arm.id
                                       WHERE arm.group_id=jobs.group_id AND prior.registration IS NULL
                                         AND prior.evaluation IS NULL AND prior.phase IN ('queued','upload','confirm')
                                         AND (prior.rep < rounds.rep OR prior.rep=rounds.rep AND arm.arm_index < jobs.arm_index)
                                   )) ORDER BY rounds.due, rounds.rowid LIMIT 1""",
                             (now, *clients, group_id, group_id, now)).fetchone()
            if row is None:
                trace = db.execute(f"""SELECT traces.*, jobs.endpoint, rounds.evaluation, rounds.build_sha256,
                                              groups_.spec AS group_spec FROM traces
                                       JOIN jobs ON traces.job=jobs.id JOIN rounds
                                         ON rounds.job=traces.job AND rounds.rep=traces.rep
                                       LEFT JOIN ablation_groups groups_ ON groups_.id=jobs.group_id
                                       WHERE traces.due<=? AND jobs.endpoint IN ({placeholders})
                                         AND (? IS NULL OR jobs.group_id=?)
                                       ORDER BY traces.due, traces.rowid LIMIT 1""",
                                   (now, *clients, group_id, group_id)).fetchone()
                if trace is None:
                    return False
                db.execute("UPDATE traces SET ticket=?, due=? WHERE job=? AND rep=? AND attempt=?",
                           (ticket, now + _CLAIM_LEASE, trace["job"], trace["rep"], trace["attempt"]))
            elif row["phase"] == "upload" and json.loads(row["delivery"] or "{}").get("controller_pair"):
                # One lease covers both uploads and their joint controller receipt.
                pair = db.execute("""SELECT r.*,j.spec,j.package_file,j.package_sha256 FROM rounds r
                                      JOIN jobs j ON r.job=j.id WHERE j.group_id=? AND j.endpoint=?
                                      AND r.phase='upload' AND r.due<=? AND r.registration IS NULL
                                      AND r.evaluation IS NULL ORDER BY j.arm_index""",
                                  (row["group_id"], row["endpoint"], now)).fetchall()
                if len(pair) != 2 or not all(json.loads(r["delivery"]).get("controller_pair") for r in pair):
                    db.execute("""UPDATE rounds SET phase='rejected',status='failed',finished=?,due=NULL,ticket=NULL,
                               error='控制机核验需要两组待上传程序，已停止。' WHERE job=? AND rep=?""",
                               (now, row["job"], row["rep"]))
                    return True
                db.executemany("UPDATE rounds SET ticket=?,due=? WHERE job=? AND rep=?",
                               [(ticket, now + _UPLOAD_LEASE, r["job"], r["rep"]) for r in pair])
            else:
                # Stop can close queued/uploading rounds, but a claimed POST must first be reconciled.
                lease = _UPLOAD_LEASE if row["phase"] == "upload" else _CLAIM_LEASE
                db.execute("""UPDATE rounds SET ticket=?, due=?, phase=CASE WHEN phase='queued'
                              THEN 'confirm' ELSE phase END WHERE job=? AND rep=?""",
                           (ticket, now + lease, row["job"], row["rep"]))
        if pair:
            self._prepare_pair(clients[row["endpoint"]], pair, ticket)
            return True
        if row is None:
            self._fetch_trace(trace, clients[trace["endpoint"]], ticket)
            return True
        updates = {"due": time() + _POLL, "error": "", "refresh_requested": 0}
        audit = {}
        previous = json.loads(row["delivery"] or "{}")
        batch = _batch(row)
        plan = json.loads(row["group_spec"] or "{}").get("experiment", {})
        repairing = not batch and previous.get("sync_retry") is True
        guard = "theseus_sync" in previous or previous.get("guarded_submit") or previous.get("controller_status")
        try:
            client = clients[row["endpoint"]]
            if row["phase"] == "upload":
                package = agent_package.AgentPackage(self._package_dir / row["package_file"], row["package_sha256"])
                if batch and row["retries"]:
                    # A crash here must resume the same build, not consume another retry.
                    build = uuid5(NAMESPACE_URL, f'{row["label"]}/{row["retries"]}')
                    try:
                        with self._db() as db:
                            db.execute("BEGIN IMMEDIATE")
                            package = agent_package.reissue(package, build)
                            if not db.execute("UPDATE rounds SET build_sha256=? WHERE ticket=?",
                                              (package.sha256, ticket)).rowcount:
                                return True
                    except (OSError, ValueError):
                        raise EvalPlatformError("原程序校验或补包失败，已停止提交。", status=422) from None
                try:
                    self._upload(client, package, audit, {} if batch else previous,
                                 paired=batch or plan.get("key") == "smoke")
                except RegistrationRequired:
                    # Queue only the actual requested run. Its normal persisted POST
                    # claim covers both a successful receipt and a lost response.
                    if repairing:
                        raise EvalPlatformError("补传后平台仍未确认执行侧同步，已停止，未再次提交。", status=422) from None
                    audit["registration_pending"] = True
                if repairing or batch and row["retries"]:
                    audit["sync_retry"] = True
                updates.update(phase="queued", status="queued", due=time(), delivery=_encode(audit))
            else:
                updates.update(self._advance(row, client))
        except EvalPlatformError as exc:
            updates.update(error=str(exc) if not batch else "平台请求未完成，正在核对进度。", due=time() + 30)
            rejected = exc.status is not None and 400 <= exc.status < 500
            if row["phase"] == "queued":
                if batch and missing_cli_rejection(exc):
                    self._invalidate_sync(client, row["build_sha256"])
                    if row["retries"] < plan["max_retries"]:
                        updates.update(phase="upload", status="uploading", due=time(), error="",
                                       retries=row["retries"] + 1, delivery=_encode({"sync_retry": True}))
                    else:
                        updates.update(phase="rejected", status="failed", finished=time(), due=None,
                                       error=f'执行侧缺少程序包，已重试 {row["retries"]} 次，停止提交。',
                                       delivery=_encode({**previous, "guard_rejected": True, "blocked": True}))
                elif (row["package_sha256"] and previous.get("version_id") and guard
                        and missing_cli_rejection(exc)):
                    self._invalidate_sync(client, row["package_sha256"])
                    if previous.get("submit_only") or previous.get("controller_status"):
                        updates.update(phase="rejected", status="failed", finished=time(), due=None,
                                       error="执行侧仍拒绝此版本。请核对提交服务使用的后端实例及版本标签。未重新上传。",
                                       delivery=_encode({**previous, "blocked": True, "guard_rejected": True,
                                                         "registration_pending": False}))
                    elif not repairing:
                        updates.update(phase="upload", status="uploading", due=time(), error="",
                                       delivery=_encode({**previous, "sync_retry": True, "registration_pending": False}))
                    else:
                        updates.update(phase="rejected", status="failed", finished=time(), due=None,
                                       error="平台补传后仍返回执行侧缺少 cli_package，未继续重试。",
                                       delivery=_encode({**previous, "blocked": True, "guard_rejected": True}))
                elif exc.unsent:
                    updates["phase"] = "queued"
                elif exc.status in {408, 429}:
                    # A timeout or rate limit can arrive after the platform accepted the run.
                    updates["phase"] = "confirm"
                elif rejected:
                    updates.update(phase="rejected", status="failed", finished=time(), due=None)
                    if batch:
                        updates["error"] = "平台拒绝提交，请检查评测设置。"
            elif row["phase"] == "upload" and rejected and exc.status not in {408, 409, 429}:
                updates.update(phase="rejected", status="failed", finished=time(), due=None)
                if repairing:
                    audit = {**(audit or previous), "sync_retry": True, "registration_pending": False}
                if batch:
                    updates["error"] = "程序未通过上传或核验，已停止提交。"
                if audit or batch:
                    updates["delivery"] = _encode({**audit, "blocked": True})
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            stopping = db.execute("SELECT stop_requested FROM jobs WHERE id=?", (row["job"],)).fetchone()[0] is not None
            phase = updates.get("phase", "confirm" if row["phase"] == "queued" else row["phase"])
            if stopping and phase in {"queued", "rejected"}:
                updates.update(phase="complete", status="aborted", finished=time(), due=None, error="")
            elif (stopping and not (row["abort_attempted"] or updates.get("abort_attempted"))
                  and updates.get("evaluation", row["evaluation"]) is not None):
                updates.update(phase="active", due=time(), finished=None)
            fields = ", ".join(f"{name}=?" for name in updates)
            saved = db.execute(f"UPDATE rounds SET {fields}, ticket=NULL WHERE job=? AND rep=? AND ticket=?",
                               (*updates.values(), row["job"], row["rep"], ticket))
            if saved.rowcount and batch and row["phase"] == "upload":
                if phase == "queued":
                    db.execute("""UPDATE rounds SET build_sha256=?,delivery=? WHERE job=? AND phase='queued' AND rep>?""",
                               (package.sha256, _encode(audit), row["job"], row["rep"]))
                elif phase == "rejected":
                    db.execute("""UPDATE rounds SET phase='rejected',status='failed',finished=?,due=NULL,
                                  delivery=?,error=? WHERE job=? AND phase='queued' AND rep>?""",
                               (time(), updates["delivery"], updates["error"], row["job"], row["rep"]))
            fault = updates.get("runner_fault") or row["runner_fault"]
            if saved.rowcount and fault and not row["runner_fault"]:
                self._reject_cached_upload(db, row)
            if saved.rowcount and (batch or not fault) and updates.get("phase") == "complete" and "attempts" in updates:
                db.executemany("INSERT OR IGNORE INTO traces(job,rep,attempt,due) VALUES(?,?,?,?)",
                               [(row["job"], row["rep"], aid, time()) for attempt in json.loads(updates["attempts"])
                                if not eval_observability._flag(attempt.get("historical"))
                                if (aid := eval_observability.attempt_id(attempt)) is not None])
        return True

    def _prepare_pair(self, client: EvalPlatform, rows: list[sqlite3.Row], ticket: str) -> None:
        """Stage both Web binaries, then release both run requests only after full download verification."""
        audits: list[dict] = [{}, {}]
        manifest: list[eval_controller.Manifest] = []
        error = ""
        try:
            for row, audit in zip(rows, audits, strict=True):
                with self._db() as db:
                    if db.execute("SELECT count(*) FROM rounds WHERE ticket=?", (ticket,)).fetchone()[0] != 2:
                        raise EvalPlatformError("任务已停止，未提交。")
                saved = json.loads(row["delivery"])
                package = agent_package.AgentPackage(self._package_dir / row["package_file"], row["package_sha256"])
                if json.loads(row["spec"])["version"] != package.label:
                    raise EvalPlatformError("程序标签与本次任务的校验记录不符。")
                if saved.get("submit_only"):
                    audit["submit_only"] = True
                ensure_version(client, package, audit=audit, paired=True, stage_pair=True,
                               original_ref=str(saved["version_id"]) if saved.get("original_version") else None,
                               server_size=saved.get("expected_size"))
                manifest.append((audit["version_id"], audit["expected_size"], package.sha256))
            with self._db() as db:
                if db.execute("SELECT count(*) FROM rounds WHERE ticket=?", (ticket,)).fetchone()[0] != 2:
                    raise EvalPlatformError("任务已停止，未提交。")
            results = eval_controller.verify(client.base_url, manifest)
            for audit, status in zip(audits, results, strict=True):
                audit["controller_status"] = status
        except EvalPlatformError as exc:
            error = str(exc)
            for audit in audits:
                audit.update(blocked=True, controller_status="failed" if len(manifest) == 2 else "not_checked")
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT count(*) FROM rounds WHERE ticket=?", (ticket,)).fetchone()[0] != 2:
                error = "任务已停止，未提交。"
            now = time()
            phase, status, due, finished = ("rejected", "failed", None, now) if error else ("queued", "queued", now, None)
            db.executemany("""UPDATE rounds SET phase=?,status=?,due=?,finished=?,delivery=?,error=?,ticket=NULL
                              WHERE job=? AND rep=? AND ticket=?""",
                           [(phase, status, due, finished, _encode(audit), error, row["job"], row["rep"], ticket)
                            for row, audit in zip(rows, audits, strict=True)])

    def _fetch_trace(self, row: sqlite3.Row, client: EvalPlatform, ticket: str) -> None:
        summary = None
        batch = _batch(row)
        quick = batch or _quick(row)
        manual = json.loads(row["readback"]).get("manual") is True
        delays = _QUICK_TRACE_RETRY if quick else _TRACE_RETRY
        incomplete = False
        try:
            trace = eval_observability.trace(client, row["evaluation"], row["attempt"], full=True, verify_patch=quick or manual)
            stats = trace["summary"]
            readback = trace.get("readback", {"code": "parsed" if stats.get("ases") else "no_ases"})
            stats.update(eval_diagnosis.trace_markers(trace))
            if trace["events_total"] or any(stats.get(key) is not None for key in ("turns", "failed", "ases", "input_tokens")):
                summary = _encode(stats)
                incomplete = quick and (stats.get("failed") is None or batch and not stats.get("ases") or
                                        not stats["failed"] and stats.get("patch") in (None, "missing", "listed"))
        except eval_observability.TraceReadError as exc:
            readback = exc.details
        except EvalPlatformError as exc:
            readback = {"code": "read_error", "http_status": exc.http_status}
        readback["checked_at"] = time()
        if summary is None and row["summary"] is not None:
            # A failed refresh must neither destroy an earlier capture nor use
            # that saved snapshot to attest to the current artifacts.
            readback["previous_only"] = True
        retry = summary is None or incomplete
        failures = row["failures"] + int(retry)
        due = time() + delays[failures - 1] if not manual and retry and failures <= len(delays) else None
        with self._db() as db:
            db.execute("""UPDATE traces SET summary=COALESCE(?,summary),readback=?, due=?, failures=?, ticket=NULL
                          WHERE job=? AND rep=? AND attempt=? AND ticket=?""",
                       (summary, _encode(readback), due, failures, row["job"], row["rep"], row["attempt"], ticket))

    @staticmethod
    def _reject_cached_upload(db: sqlite3.Connection, row: sqlite3.Row) -> None:
        db.execute("""INSERT INTO confirmed_uploads(endpoint,sha256,version_ref) VALUES(?,?,'')
                      ON CONFLICT(endpoint,sha256) DO UPDATE SET version_ref='',synced=0""",
                   (row["endpoint"], row["build_sha256"] or row["package_sha256"]))

    def _invalidate_sync(self, client: EvalPlatform, digest: str) -> None:
        with self._db() as db:
            db.execute("UPDATE confirmed_uploads SET synced=0 WHERE endpoint=? AND sha256=?", (client.base_url, digest))

    def _upload(self, client: EvalPlatform, package: agent_package.AgentPackage, audit: dict, previous: dict,
                *, paired: bool) -> None:
        if previous.get("submit_only"):
            audit.update(submit_only=True)
            ensure_version(client, package, paired=paired, original_ref=str(previous["version_id"]),
                           server_size=previous["expected_size"], audit=audit)
            return
        with self._db() as db:
            known = db.execute("SELECT version_ref,synced FROM confirmed_uploads WHERE endpoint=? AND sha256=?",
                               (client.base_url, package.sha256)).fetchone()
        options = {"paired": True} if paired else {}
        if previous.get("sync_retry"):
            options["resync_ref"] = str(previous["version_id"])
        elif previous.get("original_version"):
            options["original_ref"] = str(previous["version_id"])
        elif known and known["synced"]:
            options["synced_ref"] = known["version_ref"]
        ref = ensure_version(client, package, confirmed_ref=known[0] if known else None, audit=audit, **options)
        with self._db() as db:
            db.execute("""INSERT INTO confirmed_uploads(endpoint,sha256,version_ref,synced) VALUES(?,?,?,?)
                          ON CONFLICT(endpoint,sha256) DO UPDATE SET version_ref=excluded.version_ref,synced=excluded.synced""",
                       (client.base_url, package.sha256, ref, int(audit.get("theseus_sync") is True)))

    def _advance(self, row: sqlite3.Row, client: EvalPlatform) -> dict:
        spec = json.loads(row["spec"])
        batch = _batch(row)
        rep = row["rep"]
        if batch:
            index, rep = eval_batch.position(spec, rep)
            spec.update(tasks=[spec["tasks"][index]], version=agent_package.package_label(row["build_sha256"]))
        if row["phase"] == "queued":
            # A pre-gate job may still be queued on upgrade. Never re-gate reads or polling.
            authorized_suite = row["authorized_suite"]
            if authorized_suite is None and spec["eval_set"] in (eval_holdout.PRIMARY, eval_holdout.DEMO):
                authorized_suite = spec["eval_set"]
            if authorized_suite != spec["eval_set"]:
                raise EvalPlatformError("旧任务缺少题单下发确认，请重新选择评测集并提交。", status=403)
            receipt = client._post_authorized_round({**spec, "repeats": [rep], "label": row["label"]},
                                                    authorized_suite=authorized_suite)
            eid = receipt.get("evaluation_id")
            updates = {"registration": receipt.get("id"), "evaluation": eid, "phase": "active" if eid else "confirm",
                       "status": receipt.get("status") or "queued", "due": time()}
            delivery = json.loads(row["delivery"] or "{}")
            if delivery.get("registration_pending"):
                updates["delivery"] = _encode({**delivery, "registration_pending": False})
            return updates
        if row["phase"] == "confirm":
            return _confirm_round(row, client, spec["eval_set"])
        eid = row["evaluation"]
        delivery = json.loads(row["delivery"])
        if (row["stop_requested"] is not None or delivery.get("auto_stop")) and not row["abort_attempted"]:
            abort_error = ""
            try:
                client.abort(eid)
            except EvalPlatformError as exc:
                abort_error = (f"平台没有接受停止请求（{exc.http_status}）。请在平台查看运行状态。"
                               if exc.http_status else "暂时无法通知平台停止评测。请在平台查看运行状态。")
            return {"abort_attempted": 1, "abort_error": abort_error, "due": time()}
        try:
            detail = client.run(eid)
        except EvalPlatformError as exc:
            if (exc.http_status or exc.status) == 404:
                return _missing_results(row, "运行详情")
            raise
        status = detail.get("status")
        if not isinstance(status, str) or not status:
            if batch:
                waiting = row["waiting"] or time()
                if time() - waiting >= _LATE_RESULTS_TIMEOUT:
                    return {"phase": "complete", "status": "failed", "finished": time(), "due": None,
                            "error": "平台未返回运行状态，无法核实。"}
                return {"waiting": waiting, "error": "运行详情缺少状态，稍后重新读取。"}
            raise EvalPlatformError("运行详情缺少状态，稍后重新读取。")
        encoded = json.dumps(detail, ensure_ascii=False)
        terminal = status in _FINAL or status == "agent_done" and not spec.get("start_judge", True)
        quick = _quick(row)
        smoke = json.loads(row["group_spec"] or "{}").get("experiment", {}).get("key") == "smoke"
        checked = time()
        if (not terminal and not quick and not smoke and not row["refresh_requested"]
                and encoded == row["detail"] and row["synced"] is not None
                and time() - row["synced"] < _REFRESH):
            return {"error": row["error"], "checked_at": checked}
        updates = {"detail": encoded, "status": status, "checked_at": checked}
        previous_events = json.loads(row["events"])
        events = previous_events
        try:
            events = client.events(eid)
            updates.update(events=json.dumps(events, ensure_ascii=False), events_error="")
            # The event API is a tail, with no guaranteed pagination. Keep positive
            # evidence of a fallback, but a full tail cannot prove its absence.
            if len(events) >= EVENTS_LIMIT:
                updates["events_error"] = _INCOMPLETE_EVENTS
        except EvalPlatformError as exc:
            updates["events_error"] = "暂时无法读取平台事件。" if batch else str(exc)
        if row["package_sha256"]:
            fault = runner_fault(events)
            if not fault or row["runner_fault"] == "missing_cli_package":
                fault = row["runner_fault"]
            if fault:
                updates["runner_fault"] = fault
                if not delivery:
                    # Diagnose pre-upgrade runs read-only. They never opt into automatic cancellation.
                    delivery = {"source": "legacy", **inspect_label(client, spec["version"], row["package_sha256"])}
                local_binary = used_local_binary(events)
                if local_binary:
                    delivery["local_binary"] = True
                if (quick and not terminal and not row["abort_attempted"] and local_binary
                        and delivery.get("source") in ("upload", "reuse") and detail.get("label") == row["label"]
                        and detail.get("evaluation_id", eid) == eid
                        and detail.get("version_id") in (None, delivery.get("version_id"))
                        and detail.get("version_label") in (None, spec["version"])):
                    delivery["auto_stop"] = True
                    updates["due"] = time()
                updates["delivery"] = _encode(delivery)
        try:
            attempts = client.attempts(eid)
        except EvalPlatformError as exc:
            if (exc.http_status or exc.status) == 404:
                return {**updates, **_missing_results(row, "答题记录")}
            return {**updates, "error": "等待平台答题记录。" if batch else str(exc),
                    "due": updates.get("due", time() + 30)}
        old_attempts = json.loads(row["attempts"])
        previous = progress_signature(json.loads(row["detail"]), previous_events, old_attempts)
        current = progress_signature(detail, events, attempts)
        changed = next((key for key in current if current[key] != previous[key]), None)
        if row["progress_at"] is None:
            changed = "initial"
        if smoke and status == "running" and hasattr(client, "artifacts"):
            size = eval_observability.running_log_size(client, eid, attempts)
            if changed in ("initial", "attempt", "status"):
                updates["log_bytes"] = None
            if size is not None:
                if size > (row["log_bytes"] or 0) and changed in (None, "event"):
                    changed = "log"
                updates["log_bytes"] = size
        if changed:
            updates.update(progress_at=time(), progress_kind=changed)
        updates.update(attempts=json.dumps(attempts, ensure_ascii=False), synced=time(), waiting=None)
        if terminal:
            if batch and status == "done" and not updates.get("runner_fault"):
                current = [a for a in attempts if not eval_observability._flag(a.get("historical"))]
                if (updates.get("events_error") or not current or len(current) == 1 and
                        (not eval_observability.attempt_id(current[0]) or not eval_ablation._task(current[0])
                         or eval_metrics.graded_result(current[0]) is None and current[0].get("status") != "error")):
                    waiting = row["waiting"] or time()
                    if time() - waiting < 90:
                        return {**updates, "waiting": waiting, "due": time() + _POLL,
                                "error": "平台已结束，正在等待完整的判题和执行记录。"}
            expected, chosen = detail.get("task_count"), len(spec.get("tasks", []))
            if chosen:  # task_count may describe the whole set rather than the chosen subset
                expected = min(expected, chosen) if type(expected) is int else chosen
            elif type(expected) is not int:
                expected = 1
            if status == "done" and len(attempts) < expected and not updates.get("runner_fault"):
                waiting = row["waiting"] or time()
                if time() - waiting < (90 if quick or batch else _LATE_RESULTS_TIMEOUT):
                    return {**updates, "waiting": waiting, "due": time() + 15,
                            "error": f"平台已结束，正在等待逐题结果写入（已收到 {len(attempts)}/{expected} 题）。"}
                updates["error"] = f"平台已结束，但只返回了 {len(attempts)}/{expected} 题的逐题结果。缺少的题请在平台核对。"
            updates.update(phase="complete", finished=time(), due=None, waiting=None)
        return updates

    @staticmethod
    def _round_status(rounds: list[sqlite3.Row]) -> dict:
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
        return {"finished_at": max((r["finished"] for r in rounds if r["finished"] is not None), default=None)
                if finished else None, "status": status}

    @classmethod
    def _summary(cls, job: sqlite3.Row, rounds: list[sqlite3.Row], *, group: bool = False) -> dict:
        spec = json.loads(job["spec"])
        if group:
            title = f"能力对比 · {spec['eval_set']} · {spec['model']}"
        else:
            version = f"ASES（{job['package_sha256'][:8]}）" if job["package_sha256"] else spec["version"]
            title = " · ".join((spec["eval_set"], version, spec["model"]))
        return {"id": job["id"], "kind": "ablation" if group else "eval", "title": spec.get("label") or title,
                **({"suite_note": eval_holdout.DEMO_NOTE} if spec["eval_set"] == eval_holdout.DEMO else {}),
                "runner_fault": next((r["runner_fault"] for r in rounds if r["runner_fault"]), ""),
                **({"experiment_key": spec["experiment"]["key"]} if group and spec.get("experiment") else {}),
                "created_at": job["created"], **cls._round_status(rounds)}

    def history(self) -> list[dict]:
        with self._db() as db:
            db.execute("BEGIN")
            grouped = defaultdict(list)
            for row in db.execute("""SELECT job, phase, status, finished, group_id, runner_fault, build_sha256
                                     FROM rounds JOIN jobs ON rounds.job=jobs.id"""):
                grouped[row["group_id"] or row["job"]].append(row)
            jobs = [self._summary(job, grouped[job["id"]]) for job in db.execute("SELECT * FROM jobs WHERE group_id IS NULL")]
            groups = [self._summary(group, grouped[group["id"]], group=True) for group in db.execute("SELECT * FROM ablation_groups")]
            collecting = {row[0] for row in db.execute("""SELECT DISTINCT group_id FROM jobs
                JOIN traces ON traces.job=jobs.id WHERE traces.due IS NOT NULL""")}
            for group in groups:
                if group["id"] in collecting and group["finished_at"] and _batch(grouped[group["id"]][0]):
                    group.update(status="collecting", finished_at=None)
            return sorted([*jobs, *groups], key=lambda entry: entry["created_at"], reverse=True)

    def stop(self, job_id: str) -> str:
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            members = "SELECT id FROM jobs WHERE (id=? OR group_id=?)"
            refs = (job_id, job_id)
            if db.execute(members, refs).fetchone() is None:
                raise EvalPlatformError("找不到要停止的评测任务。", status=404)
            now = time()
            db.execute(f"""UPDATE rounds SET phase='complete',status='aborted',finished=?,due=NULL,ticket=NULL,error=''
                          WHERE job IN ({members}) AND phase IN ('queued','upload')""", (now, *refs))
            # A claimed round holds the lease until it records the receipt or finishes polling.
            db.execute(f"""UPDATE rounds SET due=MIN(due,?) WHERE job IN ({members} AND stop_requested IS NULL)
                           AND phase IN ('active','confirm') AND ticket IS NULL AND abort_attempted IS NULL""",
                       (now, *refs))
            db.execute("UPDATE jobs SET stop_requested=? WHERE (id=? OR group_id=?) AND stop_requested IS NULL",
                       (now, *refs))
            db.execute("""UPDATE experiment_reviews SET state='skipped',ticket=NULL WHERE state IN ('waiting','running')
                          AND group_id IN (SELECT group_id FROM jobs WHERE id=? OR group_id=?)""", refs)
            rounds = list(db.execute(f"SELECT phase,status,finished FROM rounds WHERE job IN ({members})", refs))
        self._wake.set()
        return self._round_status(rounds)["status"]

    def round_connection(self, job_id: str, rep: int) -> tuple[EvalPlatform, int]:
        with self._db() as db:
            row = db.execute("""SELECT jobs.endpoint, rounds.evaluation FROM jobs JOIN rounds ON rounds.job=jobs.id
                                WHERE jobs.id=? AND rounds.rep=?""", (job_id, rep)).fetchone()
        if row is None or row["evaluation"] is None:
            raise EvalPlatformError("这轮评测还没有可查看的平台记录。", status=404)
        client = self.client_for(row["endpoint"])
        if client is None:
            raise EvalPlatformError("无法连接这轮评测所在的平台，请检查连接设置。", status=503)
        return client, row["evaluation"]

    def inspect_delivery(self, job_id: str, rep: int) -> dict:
        """Check the original version even when the preflight prevented a run being created."""
        with self._db() as db:
            row = db.execute("""SELECT j.endpoint, j.spec, j.package_sha256, r.evaluation, r.delivery, r.detail, r.build_sha256
                                FROM jobs j JOIN rounds r ON r.job=j.id WHERE j.id=? AND r.rep=?""",
                             (job_id, rep)).fetchone()
        if row is None or (row["evaluation"] is None and not json.loads(row["delivery"] or "{}").get("blocked")):
            raise EvalPlatformError("这轮评测还没有可核对的上传记录。", status=404)
        if not row["package_sha256"]:
            raise EvalPlatformError("这轮评测没有通过门户上传 ASES 程序。", status=400)
        client = self.client_for(row["endpoint"])
        if client is None:
            raise EvalPlatformError("无法连接这轮评测所在的平台，请检查连接设置。", status=503)
        label = agent_package.package_label(row["build_sha256"]) if _batch(row) else json.loads(row["spec"])["version"]
        evidence = inspect_label(client, label, row["build_sha256"] or row["package_sha256"])
        run = json.loads(row["detail"] or "{}")
        if type(run.get("version_id")) is int:
            evidence["run_version_id"] = run["version_id"]
        if run.get("version_label"):
            evidence["run_version_matches"] = run["version_label"] == label
        return evidence

    def refresh_progress(self, job_id: str) -> int:
        """Bring forward the next read of accepted runs, leaving dispatch and live leases alone."""
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            rows = list(db.execute("""SELECT r.*, j.endpoint, j.stop_requested FROM rounds r
                                      JOIN jobs j ON j.id=r.job WHERE j.id=? OR j.group_id=?""", (job_id, job_id)))
            if not rows:
                raise FileNotFoundError(job_id)
            if self.client_for(rows[0]["endpoint"]) is None:
                raise EvalPlatformError("请恢复该任务原来的平台地址以继续同步。", status=409)
            now = time()
            pending = [(now, r["job"], r["rep"]) for r in rows
                       if r["phase"] == "active" and r["evaluation"] and r["due"] is not None
                       and r["ticket"] is None and not r["refresh_requested"] and r["stop_requested"] is None
                       and not json.loads(r["delivery"]).get("auto_stop")]
            db.executemany("UPDATE rounds SET due=min(?,due), refresh_requested=1 WHERE job=? AND rep=?", pending)
        if pending:
            self._wake.set()
        return len(pending)

    def refresh_traces(self, job_id: str, rep: int) -> int:
        """Queue one read per current attempt. Even excluded rounds can be inspected."""
        client, eid = self.round_connection(job_id, rep)
        with self._db() as db:
            row = db.execute("""SELECT r.*,j.group_id,j.package_sha256,g.spec AS group_spec FROM rounds r
                                JOIN jobs j ON j.id=r.job LEFT JOIN ablation_groups g ON g.id=j.group_id
                                WHERE r.job=? AND r.rep=?""", (job_id, rep)).fetchone()
        plan = json.loads(row["group_spec"] or "{}").get("experiment", {})
        if row["phase"] != "complete" or not row["package_sha256"] or plan.get("formal"):
            raise EvalPlatformError("请在已结束的开发评测中补取执行记录。", status=409)
        def current_ids(attempts: list[dict]) -> set[str]:
            return {aid for attempt in attempts if not eval_observability._flag(attempt.get("historical"))
                    if (aid := eval_observability.attempt_id(attempt)) is not None}

        ids = current_ids(json.loads(row["attempts"]))
        import_attempts = not ids
        # Older portals could finish before the platform published any attempts.
        if import_attempts:
            detail = client.run(eid)
            if detail.get("label") != row["label"] or detail.get("evaluation_id", eid) != eid:
                raise EvalPlatformError("无法确认原运行编号与标签，未导入答题记录。", status=409)
            attempts = client.attempts(eid)
            ids = current_ids(attempts)
        if not ids:
            raise EvalPlatformError("平台未提供本轮可用的答题编号，未重新提交任务。", status=404)
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            review = db.execute("SELECT state FROM experiment_reviews WHERE group_id=?", (row["group_id"],)).fetchone()
            if (review and review["state"] in ("running", "waiting") or
                    db.execute("SELECT 1 FROM traces WHERE job=? AND rep=? AND due IS NOT NULL", (job_id, rep)).fetchone()):
                raise EvalPlatformError("本轮正在收集或分析记录，请稍后查看。", status=409)
            if import_attempts:
                db.execute("UPDATE rounds SET attempts=? WHERE job=? AND rep=?", (_encode(attempts), job_id, rep))
            db.executemany("""INSERT INTO traces(job,rep,attempt,due,readback) VALUES(?,?,?,?,?)
                              ON CONFLICT(job,rep,attempt) DO UPDATE SET due=excluded.due,readback=excluded.readback""",
                           [(job_id, rep, aid, time(), _encode({"manual": True})) for aid in ids])
            if review and review["state"] != "skipped" and not row["runner_fault"]:
                db.execute("UPDATE experiment_reviews SET state='waiting',report=NULL WHERE group_id=?", (row["group_id"],))
        self._wake.set()
        return len(ids)

    @staticmethod
    def _rounds_view(rounds: list[sqlite3.Row]) -> list[dict]:
        rows = [{"rep": r["rep"], "label": r["label"], "status": r["status"], "phase": r["phase"],
                 **({"version": agent_package.package_label(r["build_sha256"]), "retries": r["retries"]}
                    if _batch(r) else {}),
                 "runner_fault": r["runner_fault"], "delivery": json.loads(r["delivery"]),
                 "progress_at": r["progress_at"], "abort_attempted": bool(r["abort_attempted"]),
                 "abort_failed": bool(r["abort_error"]),
                 "registration_id": r["registration"], "evaluation_id": r["evaluation"],
                 "synced_at": r["synced"], "error": " ".join(filter(None, (r["error"], r["abort_error"]))),
                 "events_error": r["events_error"], "run": json.loads(r["detail"]),
                 "attempts": json.loads(r["attempts"]), "events": json.loads(r["events"])} for r in rounds]
        for row, stored in zip(rows, rounds):
            if row["phase"] == "active":
                attempts = [a for a in row["attempts"] if not eval_observability._flag(a.get("historical"))]
                single = attempts[0] if len(attempts) == 1 else {}
                row["live"] = {"checked_at": stored["checked_at"] or stored["synced"],
                               "change": stored["progress_kind"],
                               "pending": bool(stored["refresh_requested"] or stored["ticket"]),
                               "log_bytes": stored["log_bytes"], "incomplete": bool(stored["error"])}
                for key in ("tokens_total", "tool_calls", "model_calls"):
                    values = (row["run"].get(key), single.get(key))
                    row["live"][key] = max((n for n in values if type(n) is int and n >= 0), default=None)
            # Apply the same display and evidence rules to snapshots saved before the upgrade.
            if len(row["events"]) >= EVENTS_LIMIT and not row["events_error"]:
                row["events_error"] = _INCOMPLETE_EVENTS
            row["error"] = public_message(row["error"])
            for item in (row["run"], *row["events"]):
                for key in ("error", "message", "detail", "msg", "text"):
                    if isinstance(item.get(key), str):
                        item[key] = public_message(item[key])
        return rows

    def _collect_group(self, db: sqlite3.Connection, group: sqlite3.Row) -> tuple[dict, dict]:
        members = list(db.execute("SELECT * FROM jobs WHERE group_id=? ORDER BY arm_index", (group["id"],)))
        rounds = defaultdict(list)
        for row in db.execute("""SELECT rounds.* FROM rounds JOIN jobs ON rounds.job=jobs.id WHERE group_id=?
                                 ORDER BY rep""", (group["id"],)):
            rounds[row["job"]].append(row)
        traces, reads = defaultdict(dict), defaultdict(dict)
        for row in db.execute("""SELECT traces.* FROM traces JOIN jobs ON traces.job=jobs.id
                                 WHERE group_id=?""", (group["id"],)):
            key = row["rep"], row["attempt"]
            reads[row["job"]][key] = row
            info = json.loads(row["readback"] or "{}")
            if row["summary"] is not None and not info.get("previous_only") and not info.get("manual"):
                traces[row["job"]][key] = json.loads(row["summary"])
        result = self._summary(group, [row for rows in rounds.values() for row in rows], group=True)
        spec = json.loads(group["spec"])
        plan = spec.get("experiment", {})
        batch = plan.get("batch")
        result["spec"] = {key: spec[key] for key in ("eval_set", "model", "tasks", "repeats") if key in spec}
        result["spec"].update(start_judge=spec.get("start_judge", True), program="ases")
        result["can_sync"] = self.client_for(group["endpoint"]) is not None
        arms, tasks = [], []
        for member in members:
            ident, index = member["id"], member["arm_index"]
            rows = self._rounds_view(rounds[ident])
            if batch or not plan.get("formal"):
                _attach_readbacks(rows, reads[ident])
            arm = {"index": index, "id": ident, "abilities": json.loads(member["abilities"]) if member["abilities"] else None,
                   "version": json.loads(member["spec"])["version"], "status": self._round_status(rounds[ident])["status"],
                   "errors": list(dict.fromkeys(row["error"] for row in rows if row["error"])), "rounds": rows}
            valid = eval_batch.assess(plan, arm, traces[ident]) if batch else [row for row in rows if not row["runner_fault"]]
            stats, uses, by_task = eval_ablation.arm_totals(valid, traces[ident])
            arms.append({**arm, "stats": stats, "uses": uses,
                         "versus": eval_ablation.versus(tasks[0], by_task) if tasks else None})
            tasks.append(by_task)
        result.update(arms=arms, tasks=eval_ablation.task_cells(spec.get("tasks", []), tasks))
        if batch:
            progress = result["progress"] = eval_batch.progress(plan, arms)
            if progress["done"] < progress["total"] and result["finished_at"] is not None:
                result.update(status="collecting", finished_at=None)
            elif result["status"] == "done" and progress["excluded"]:
                result["status"] = "partial"
        if plan:
            result["delivery_retry"] = "retry_of" in json.loads(group["request"])
            rejected_pair = (
                not batch and plan["key"] == "smoke" and len(arms) == 2 and all(len(arm["rounds"]) == 1 for arm in arms)
                and all(row["phase"] == "rejected" and not row["registration_id"] and not row["evaluation_id"]
                        for arm in arms for row in arm["rounds"]))
            result["can_retry_delivery"] = rejected_pair and all(
                _unsubmitted_upload(a["rounds"][0]["delivery"]) for a in arms)
            result["needs_backend_repair"] = rejected_pair and all(
                _needs_backend(a["rounds"][0]["delivery"]) for a in arms)
            if (result["needs_backend_repair"] or result["can_retry_delivery"]) and eval_controller.configured(group["endpoint"]):
                result["auto_repair"] = True
            result["experiment"] = plan
            review = db.execute("SELECT state,report,analysis_model FROM experiment_reviews WHERE group_id=?",
                                (group["id"],)).fetchone()
            if review:
                result["diagnosis"] = {**json.loads(review["report"] or "{}"), "status": review["state"]}
                if review["analysis_model"] is not None:
                    result["diagnosis"]["requested_model"] = review["analysis_model"]
                # Older saved rule reports attributed a platform grade to the program
                # even when the corresponding trace had never been read.
                for case in result["diagnosis"].get("evidence", []):
                    case["facts"] = [eval_diagnosis.legacy_fact(fact) for fact in case["facts"]]
                if plan["key"] == "smoke" and review["state"] == "ready":
                    eval_diagnosis.reconcile_smoke_grades(result["diagnosis"])
        return result, traces

    def _review(self) -> None:
        while not self._stop.is_set():
            try:
                if self.review_once():
                    continue
            except Exception:
                _LOG.exception("Could not update experiment reviews")
            self._stop.wait(2)

    def review_once(self, group_id: str | None = None) -> bool:
        """Run analysis off the polling thread. Wait for late traces or their final retry."""
        ticket = uuid4().hex
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            group = db.execute("""SELECT g.*,r.analysis_model AS review_model FROM ablation_groups g
                                  JOIN experiment_reviews r ON g.id=r.group_id
                                  WHERE r.state='waiting' AND (? IS NULL OR g.id=?) AND NOT EXISTS (
                                      SELECT 1 FROM jobs j JOIN rounds a ON a.job=j.id
                                      WHERE j.group_id=g.id AND a.due IS NOT NULL)
                                  AND NOT EXISTS (
                                      SELECT 1 FROM jobs j JOIN traces t ON t.job=j.id
                                      WHERE j.group_id=g.id AND t.due IS NOT NULL)
                                  ORDER BY g.created LIMIT 1""", (group_id, group_id)).fetchone()
            if group is None:
                return False
            db.execute("UPDATE experiment_reviews SET state='running',ticket=? WHERE group_id=?", (ticket, group["id"]))
        try:
            with self._db() as db:
                db.execute("BEGIN")
                result, traces = self._collect_group(db, group)
            plan, arms = result["experiment"], result["arms"]
            metrics = eval_metrics.experiment_metrics(plan, arms, traces)
            override = group["review_model"]
            report = eval_diagnosis.diagnose(plan, arms, traces, metrics=metrics, client=self.client_for(group["endpoint"]),
                                             inferhub=override is not None or plan["inferhub"],
                                             model=plan["analysis_model"] if override is None else override)
            state = "ready"
        except Exception:
            _LOG.exception("Could not analyze experiment %s", group["id"])
            state, report = "failed", {"note": "分析失败，原始评测结果已保存。"}
        with self._db() as db:
            db.execute("""UPDATE experiment_reviews SET state=?,report=?,ticket=NULL
                          WHERE group_id=? AND ticket=?""", (state, _encode(report), group["id"], ticket))
        return True

    def retry_review(self, job_id: str, *, analysis_model: str | None = None) -> None:
        if analysis_model not in (None, "") and not eval_diagnosis.valid_analysis_model(analysis_model):
            raise EvalPlatformError("分析模型 ID 无效，请选择对话模型。", status=400)
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            group = db.execute("SELECT spec,endpoint FROM ablation_groups WHERE id=?", (job_id,)).fetchone()
            plan = json.loads(group["spec"]).get("experiment", {}) if group else {}
            smoke = plan.get("key") == "smoke" and not plan.get("formal")
            if not plan or plan.get("formal") or (analysis_model is None and not smoke and not plan.get("inferhub")):
                raise EvalPlatformError("本次实验未启用 InferHub 分析。")
            if not db.execute("""UPDATE experiment_reviews SET state='waiting',analysis_model=?,report=NULL
                                 WHERE group_id=? AND state IN ('ready','failed')""", (analysis_model, job_id)).rowcount:
                raise EvalPlatformError("分析尚未结束或实验已停止。", status=409)
            if smoke and self.client_for(group["endpoint"]):
                # Legacy summaries lost the terminal error. Refresh both logs once,
                # including previously successful reads. No run or grading request.
                db.execute("""UPDATE traces SET due=?,readback=? WHERE due IS NULL AND EXISTS (
                                  SELECT 1 FROM jobs j JOIN rounds r ON r.job=j.id
                                  WHERE j.group_id=? AND r.job=traces.job AND r.rep=traces.rep
                                  AND r.evaluation IS NOT NULL AND r.runner_fault='')""",
                           (time(), _encode({"manual": True}), job_id))
            if plan.get("key") == "quick" and self.client_for(group["endpoint"]):
                # Re-check late evidence on request, without another upload, run or grading request.
                db.execute("""UPDATE traces SET due=? WHERE job IN (SELECT id FROM jobs WHERE group_id=?)
                              AND failures>0 AND due IS NULL""", (time(), job_id))
        self._wake.set()

    @staticmethod
    def _group_view(result: dict, traces: dict) -> dict:
        if plan := result.get("experiment"):
            result["experiment_metrics"] = eval_metrics.experiment_metrics(plan, result["arms"], traces)
            if check := result["experiment_metrics"].get("check"):
                if check["runner_fault"]:
                    state = result.get("diagnosis", {}).get("status", "ready")
                    result["diagnosis"] = {**eval_diagnosis.delivery_issue(), "status": state}
                diagnosis = result.get("diagnosis", {})
                eligible = not check["runner_fault"] and not check["preflight_blocked"]
                check["analysis_ok"] = eligible and diagnosis.get("status") == "ready" and (
                    (not plan.get("inferhub") and "requested_model" not in diagnosis)
                    or diagnosis.get("source") == "inferhub")
                check["loop_verified"] = check["verified"] and check["analysis_ok"]
        for arm in result["arms"]:
            fields = ("rep", "status", "evaluation_id", "synced_at", "progress_at", "runner_fault", "delivery",
                      "abort_attempted", "abort_failed", "events_error")
            if plan and plan["key"] == "smoke":
                fields += ("phase", "registration_id", "error")
            if plan and plan.get("batch"):
                fields += ("phase", "state", "code", "check", "retries", "task", "repeat_index", "version")
                if plan["formal"]:
                    for row in arm["rounds"]:
                        row.pop("reads", None)
            arm["rounds"] = [{**{key: row[key] for key in fields}, "reads": row.get("reads", []),
                              **({"live": row["live"]} if "live" in row else {}),
                              "tokens_total": row["run"].get("tokens_total"),
                              "tool_calls": row["run"].get("tool_calls")}
                             for row in arm["rounds"]]
        return result

    def get(self, job_id: str) -> dict:
        with self._db() as db:
            db.execute("BEGIN")
            job = db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            if job is None:
                group = db.execute("SELECT * FROM ablation_groups WHERE id=?", (job_id,)).fetchone()
                if group is None:
                    raise FileNotFoundError(job_id)
                result, traces = self._collect_group(db, group)
                db.commit()
                return self._group_view(result, traces)
            rounds = list(db.execute("SELECT * FROM rounds WHERE job=? ORDER BY rep", (job_id,)))
            reads = {(row["rep"], row["attempt"]): row for row in db.execute("SELECT * FROM traces WHERE job=?", (job_id,))}
            parent = db.execute("SELECT spec FROM ablation_groups WHERE id=?", (job["group_id"],)).fetchone()
        result = self._summary(job, rounds)
        result["spec"] = json.loads(job["spec"])
        if job["package_sha256"] is not None:
            result["spec"].update(program="ases", sha256=job["package_sha256"])
        plan = json.loads(parent["spec"]).get("experiment", {}) if parent else {}
        if job["group_id"] is not None:
            result["group"] = job["group_id"]
            if plan:
                result["experiment_arm"] = plan["arms"][job["arm_index"]]
                if plan.get("formal"):
                    result["formal"] = True
        if job["group_id"] is not None or job["package_sha256"] is not None:
            result["spec"]["abilities"] = json.loads(job["abilities"]) if job["abilities"] is not None else None
        result["can_sync"] = self.client_for(job["endpoint"]) is not None
        result["rounds"] = self._rounds_view(rounds)
        if job["package_sha256"] is not None and not plan.get("formal"):
            _attach_readbacks(result["rounds"], reads)
            if plan.get("batch"):
                traces = {key: json.loads(r["summary"]) for key, r in reads.items() if r["summary"]
                          and not json.loads(r["readback"] or "{}").get("previous_only")}
                eval_batch.assess(plan, {"index": job["arm_index"], "rounds": result["rounds"]}, traces)
                if result["finished_at"] and any(r["state"] == "collecting" for r in result["rounds"]):
                    result.update(status="collecting", finished_at=None)
        return result
