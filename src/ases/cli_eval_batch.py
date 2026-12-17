"""Foreground driver for a single durable platform experiment."""

import argparse
import json
import sys
import time

from ases import config, eval_experiments
from ases.eval_platform import EvalPlatform, EvalPlatformError
from ases.eval_settings import EvalConnection
from ases.eval_tasks import EvalTasks


def _progress(progress: dict) -> str:
    groups = " · ".join(f'{g["name"]} {g["done"]}/{g["total"]}' for g in progress["groups"])
    reasons = "、".join(f"{code} × {n}" for code, n in progress["reasons"].items())
    eta = progress["eta_s"]
    estimate = f"估算剩余 {eta:.0f} 秒" if eta is not None else "暂无法估算剩余时间"
    if progress["done"] == progress["total"]:
        estimate = "已结束"
    return (f'第 {progress["current"]}/{progress["tasks"]} 题 · {groups} · 平台判通过 {progress["platform_passed"]}'
            f' · 已核实 {progress["verified"]} · 被排除 {len(progress["excluded"])} {reasons} · {estimate}')


def _summary(job: dict) -> dict:
    metrics = job["experiment_metrics"]
    # Keep the paired statistics, without task names, version labels or platform IDs.
    comparisons = [{key: value for key, value in item.items()
                    if key not in ("paired", "win_tasks", "loss_tasks", "single_task")}
                   for item in metrics["comparisons"]]
    return {"id": job["id"], "status": job["status"], "progress": job["progress"],
            "comparisons": comparisons, "check": metrics.get("check")}


def run(args: argparse.Namespace) -> None:
    folder = args.jobs_dir or config.RUNS_DIR / "portal-jobs"
    folder.mkdir(parents=True, exist_ok=True)
    tasks = EvalTasks(folder / "eval-tasks.sqlite3", EvalPlatform.from_env(args.base_url))
    if tasks.client is None:
        EvalConnection(folder / "eval-platform.json", tasks)
    client = tasks.client
    if client is None:
        raise EvalPlatformError("请先在门户保存平台连接，或设置 ASES_EVAL_BASE_URL。")
    selection = {"key": args.recipe, "batch": True, "max_retries": args.max_retries}
    if args.suite:
        selection["suite"] = args.suite
    if args.model:
        selection["model"] = args.model
    if args.resume:
        job_id = tasks.resume_batch(selection)
    else:
        if args.recipe == "formal" and not args.suite:
            raise EvalPlatformError("请用 --suite 指定独立验收评测集。")
        selection.setdefault("suite", eval_experiments.PAIR_SUITE if args.recipe in eval_experiments.PAIR_RECIPES
                             else eval_experiments.PILOT_SUITE)
        try:
            if not args.model:
                selection["model"] = eval_experiments.catalog(client)["defaults"]["model"]
            plan = eval_experiments.preview(client, selection)
            request = {"experiment": selection, "digest": plan["digest"]}
            if args.unlock_holdout or args.reason or args.confirm_previous is not None:
                request["holdout"] = {"checked": True, "slug": args.unlock_holdout, "reason": args.reason}
                if args.confirm_previous is not None:
                    request["holdout"]["confirm_previous"] = args.confirm_previous
            job_id = tasks.submit(request)
        except EvalPlatformError as exc:
            if exc.http_status:
                raise EvalPlatformError(f"平台返回 HTTP {exc.http_status}，未创建任务。") from None
            raise
    next_update = 0.0
    while True:
        if time.monotonic() >= next_update:
            print(_progress(tasks.get(job_id)["progress"]), file=sys.stderr, flush=True)
            next_update = time.monotonic() + 15
        if tasks.sync_once(job_id):
            continue
        job = tasks.get(job_id)
        if job["finished_at"] is not None:
            if tasks.review_once(job_id):
                job = tasks.get(job_id)
            print(_progress(job["progress"]), file=sys.stderr)
            print(json.dumps(_summary(job), ensure_ascii=False, sort_keys=True, allow_nan=False))
            return
        time.sleep(1)
