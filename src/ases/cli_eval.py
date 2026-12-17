"""Read and submit evaluations through the external platform API."""

import argparse
import json
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from ases import abilities, agent_package, eval_controller, eval_dispatch, eval_experiments, eval_holdout
from ases.eval_platform import ENGINES, EvalPlatform, EvalPlatformError
from ases.eval_program import RegistrationRequired, ensure_version, missing_cli_rejection
from ases.platform import atomic_replace


def register(subparsers: argparse._SubParsersAction) -> None:
    command = subparsers.add_parser("eval", help="connect to an external eval platform")
    command.add_argument("--base-url", help="platform address (default: ASES_EVAL_BASE_URL)")
    commands = command.add_subparsers(dest="eval_command", required=True)
    mock = commands.add_parser("mock-server", help="serve a local demo eval platform")
    mock.add_argument("--host", default="127.0.0.1")
    mock.add_argument("--port", type=int, default=8799)
    mock.add_argument("--speed", type=float, default=1)
    mock.add_argument("--auth-token", default="")
    commands.add_parser("suites", help="list platform evaluation sets")
    split = commands.add_parser("split", help="登记 Pro V2 Python 的诊断半份和保留半份")
    split.add_argument("--suite", choices=[eval_holdout.PRO_V2], required=True)
    commands.add_parser("check-controller", help="只读检查 SSH 和控制机补包配置，不上传或提交任务")
    batch = commands.add_parser("batch", help="逐题提交平台预设实验，自动补包并收集执行记录")
    batch.add_argument("--recipe", required=True, choices=tuple(eval_experiments.RECIPES),
                       help="paired5 试跑五题，paired 比较整套开发题，两组各一轮")
    batch.add_argument("--resume", action="store_true", help="继续当前平台下最近一次匹配的批量任务")
    batch.add_argument("--suite", help="指定评测集")
    batch.add_argument("--model", help="指定答题模型")
    batch.add_argument("--max-retries", type=int, default=2, help="每次作答缺包时最多重试几次，默认 2")
    batch.add_argument("--jobs-dir", type=Path, help="门户任务目录，默认使用 runs/portal-jobs")
    tasks = commands.add_parser("tasks", help="list tasks and short IDs in an evaluation set")
    tasks.add_argument("suite")
    commands.add_parser("versions", help="list registered platform versions")
    version = commands.add_parser("register-version", help="register version metadata on the platform")
    version.add_argument("label")
    version.add_argument("--engine", choices=ENGINES, required=True)
    version.add_argument("--commit-sha")
    version.add_argument("--notes")
    upload = commands.add_parser("upload-binary", help="upload a binary to a registered version")
    upload.add_argument("version")
    upload.add_argument("file", type=Path)
    upload.add_argument("--cli-package", action="store_true", help="request the OpenCode runner's cli_package artifact")
    upload.add_argument("--confirm-upload", action="store_true", required=True, help="confirm replacing the version's binary")
    package = commands.add_parser("package", help="save the current ASES program as a Linux binary")
    package.add_argument("--out", type=Path, required=True)
    submit = commands.add_parser("submit", help="submit a platform evaluation")
    run_ases = commands.add_parser("run-ases", help="package, upload and evaluate the current ASES code")
    for configurable in (package, run_ases):
        configurable.add_argument("--window", type=int, help="写入程序的每个 Agent 上下文上限，例如 200000。")
        configurable.add_argument("--opencode", choices=("scout", "native"),
                                  help="打包 OpenCode，作为只读前哨（scout）或独立对照（native）。")
        configurable.add_argument("--abilities", type=_abilities, metavar="a,b,c",
                                  help="以逗号分隔的能力列表，留空字符串关闭全部能力。默认全部开启，native 模式禁用。")
    for run in (submit, run_ases, batch):
        run.add_argument("--unlock-holdout", metavar="SLUG", default="", help="填写本次解锁的保留集名称")
        run.add_argument("--reason", "--holdout-reason", default="", help="说明解锁理由，不要填写敏感信息")
        run.add_argument("--confirm-previous", metavar="ID", help="确认已看过上一次下发记录，填写提示中的编号")
    for run in (submit, run_ases):
        run.add_argument("--suite", required=True)
        run.add_argument("--allow-excluded", action="store_true", help="允许下发默认排除的题单")
        run.add_argument("--model", required=True)
        run.add_argument("--variant", choices=("new", "baseline"))
        run.add_argument("--repeat", type=int, action="append", help="repeat index, can be passed more than once")
        run.add_argument("--task", action="append", help="task short_id, can be passed more than once")
        run.add_argument("--label")
    submit.add_argument("--version", required=True)
    submit.add_argument("--engine", choices=ENGINES, required=True)
    submit.add_argument("--kind")
    submit.add_argument("--remark")
    submit.add_argument("--no-judge", action="store_true")
    run_ases.set_defaults(engine="opencode", version=None, kind=None, remark=None, no_judge=False)
    runs = commands.add_parser("runs", help="list recent platform runs")
    runs.add_argument("--suite")
    runs.add_argument("--page", type=int, default=1)
    for action in ("run", "attempts"):
        item = commands.add_parser(action, help=f"show platform {action} by evaluation_id")
        item.add_argument("evaluation_id", type=int)
    command.set_defaults(handler=_run)


def _abilities(value: str) -> tuple[str, ...]:
    try:
        return abilities.validate([part.strip() for part in value.split(",")] if value.strip() else [])
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from None


def _build(directory: Path, args: argparse.Namespace) -> agent_package.AgentPackage:
    settings = {key: value for key in ("abilities", "window", "opencode") if (value := getattr(args, key)) is not None}
    return agent_package.build(directory, **settings)


def _run(args: argparse.Namespace) -> None:
    if args.eval_command == "batch":
        from ases.cli_eval_batch import run

        return run(args)
    if args.eval_command == "mock-server":
        from ases.eval_mock import serve

        serve(args.host, args.port, speed=args.speed, auth_token=args.auth_token,
              faults=os.environ.get("ASES_EVAL_MOCK_FAULTS", ""))
        return
    if args.eval_command == "package":
        args.out.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix=".ases-package-", dir=args.out.parent) as directory:
            package = _build(Path(directory), args)
            atomic_replace(package.path, args.out)
        print(json.dumps({"label": package.label, "sha256": package.sha256}, indent=2))
        return
    if args.eval_command == "check-controller":
        endpoint = args.base_url or os.environ.get("ASES_EVAL_REPAIR_URL", "").strip().rstrip("/")
        eval_controller.verify(endpoint, [])
        print("SSH 和控制机本地配置检查通过。执行侧 API 权限和程序下载将在任务中核验。")
        return
    client = EvalPlatform.from_env(args.base_url)
    if client is None:
        raise EvalPlatformError("请设置 ASES_EVAL_BASE_URL 或通过 ases eval --base-url 提供平台地址。")
    match args.eval_command:
        case "suites":
            result = client.suites()
        case "split":
            halves = eval_dispatch.split(client, register=True)
            result = {args.suite + "#" + key: len(ids) for key, ids in halves.items()}
        case "tasks":
            if args.suite in (eval_holdout.DIAG, eval_holdout.HOLDOUT):
                result = [{"short_id": task} for task in eval_dispatch.task_ids(client, args.suite)]
            else:
                result = client.tasks(args.suite)
        case "versions":
            result = client.versions()
        case "register-version":
            result = client.register_version(args.label, args.engine, commit_sha=args.commit_sha, notes=args.notes)
        case "upload-binary":
            if args.cli_package:
                contract = client.artifact_contract()
                if not (contract.selects_cli or contract.implicit_kind):
                    raise EvalPlatformError("平台未提供兼容的 cli_package 上传方式。")
                result = client.upload_binary(args.version, args.file, contract=contract)
                if "theseus_sync" in result and result["theseus_sync"] is not True:
                    raise EvalPlatformError("文件已上传，平台未确认执行侧同步。请使用 run-ases 或门户启动评测。")
                if result.get("kind") not in (None, "cli_package") and result.get("theseus_sync") is not True:
                    raise EvalPlatformError("上传回执未登记为 cli_package，请核对版本产物清单。")
            else:
                result = client.upload_binary(args.version, args.file)
        case "submit" | "run-ases":
            data = {"eval_set": args.suite, "agent_engine": args.engine, "model": args.model,
                    "start_judge": not args.no_judge}
            for name, value in (("version", args.version), ("variant", args.variant), ("repeats", args.repeat),
                                ("tasks", args.task), ("label", args.label), ("kind", args.kind),
                                ("remark", args.remark)):
                if value is not None:
                    data[name] = value
            data = client.submission(data, version_required=args.eval_command == "submit")
            unlock = eval_dispatch.Unlock(args.unlock_holdout, args.reason, args.confirm_previous)
            authorized_suite = eval_dispatch.authorize(client, data, unlock, allow_excluded=args.allow_excluded)
            if args.eval_command == "run-ases":

                def progress(message: str) -> None:
                    print(message, file=sys.stderr, flush=True)

                progress("正在打包 ASES…")
                with TemporaryDirectory(prefix="ases-package-") as directory:
                    package = _build(Path(directory), args)
                    data["version"] = package.label
                    audit = {}
                    try:
                        ensure_version(client, package, progress=progress, audit=audit)
                    except RegistrationRequired:
                        progress("平台尚未确认同步，将通过本次任务核对执行侧版本。")
                    progress("正在下发评测任务…")
                    unlock.record()
                    try:
                        result = client._post_authorized_round(data, authorized_suite=authorized_suite)
                    except EvalPlatformError as exc:
                        if audit.get("controller_status") or "theseus_sync" not in audit or not missing_cli_rejection(exc):
                            raise
                        progress("平台明确拒绝缺包请求，正在补传同一程序。")
                        ensure_version(client, package, progress=progress, resync_ref=str(audit["version_id"]))
                        result = client._post_authorized_round(data, authorized_suite=authorized_suite)
            else:
                unlock.record()
                result = client._post_authorized_round(data, authorized_suite=authorized_suite)
        case "runs":
            result = client.runs(suite=eval_holdout.platform_suite(args.suite) if args.suite else None, page=args.page)
        case "run":
            result = client.run(args.evaluation_id)
        case "attempts":
            result = client.attempts(args.evaluation_id)
    print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
