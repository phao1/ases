"""Read and submit evaluations through the external platform API."""

import argparse
import json
import os
from pathlib import Path

from ases.eval_platform import ENGINES, EvalPlatform, EvalPlatformError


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
    upload.add_argument("--confirm-upload", action="store_true", required=True, help="confirm replacing the version's binary")
    submit = commands.add_parser("submit", help="submit a platform evaluation")
    submit.add_argument("--suite", required=True)
    submit.add_argument("--version", required=True)
    submit.add_argument("--engine", choices=ENGINES, required=True)
    submit.add_argument("--model", required=True)
    submit.add_argument("--variant", choices=("new", "baseline"))
    submit.add_argument("--repeat", type=int, action="append", help="repeat index, can be passed more than once")
    submit.add_argument("--task", action="append", help="task short_id, can be passed more than once")
    submit.add_argument("--label")
    submit.add_argument("--kind")
    submit.add_argument("--remark")
    submit.add_argument("--no-judge", action="store_true")
    runs = commands.add_parser("runs", help="list recent platform runs")
    runs.add_argument("--suite")
    runs.add_argument("--page", type=int, default=1)
    for action in ("run", "attempts"):
        item = commands.add_parser(action, help=f"show platform {action} by evaluation_id")
        item.add_argument("evaluation_id", type=int)
    command.set_defaults(handler=_run)


def _run(args: argparse.Namespace) -> None:
    if args.eval_command == "mock-server":
        from ases.eval_mock import serve

        serve(args.host, args.port, speed=args.speed, auth_token=args.auth_token,
              faults=os.environ.get("ASES_EVAL_MOCK_FAULTS", ""))
        return
    client = EvalPlatform.from_env(args.base_url)
    if client is None:
        raise EvalPlatformError("请设置 ASES_EVAL_BASE_URL 或通过 ases eval --base-url 提供平台地址。")
    match args.eval_command:
        case "suites":
            result = client.suites()
        case "tasks":
            result = client.tasks(args.suite)
        case "versions":
            result = client.versions()
        case "register-version":
            result = client.register_version(args.label, args.engine, commit_sha=args.commit_sha, notes=args.notes)
        case "upload-binary":
            result = client.upload_binary(args.version, args.file)
        case "submit":
            data = {"eval_set": args.suite, "version": args.version, "agent_engine": args.engine,
                    "model": args.model, "start_judge": not args.no_judge}
            for name, value in (("variant", args.variant), ("repeats", args.repeat),
                                ("tasks", args.task), ("label", args.label), ("kind", args.kind),
                                ("remark", args.remark)):
                if value is not None:
                    data[name] = value
            result = client.submit(data)
        case "runs":
            result = client.runs(suite=args.suite, page=args.page)
        case "run":
            result = client.run(args.evaluation_id)
        case "attempts":
            result = client.attempts(args.evaluation_id)
    print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
