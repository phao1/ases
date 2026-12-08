"""CLI entry points for comparing repositories and serving the portal."""

import argparse
import json
from dataclasses import replace
from pathlib import Path

from ases.agents.rlm import configured_runner
from ases.compare import CompareSpec, ComparisonJob, estimate
from ases.compare.engine import CompareRuntime
from ases.compare.privacy import Redactor
from ases.compare.spec import BIG_WINDOW, SMALL_WINDOW
from ases.core.messages import PROTOCOLS
from ases.core.techniques import Techniques
from ases.knowledge import PROFILES
from ases.repository import excluded


def register(subparsers: argparse._SubParsersAction) -> None:
    compare = subparsers.add_parser("compare", help="compare ASES and reference groups on a repository")
    compare.add_argument("--repo", required=True)
    compare.add_argument("--ref", default="")
    prompt = compare.add_mutually_exclusive_group(required=True)
    prompt.add_argument("--prompt")
    prompt.add_argument("--prompt-file", type=Path)
    compare.add_argument("--mode", choices=("edit", "qa"), required=True)
    compare.add_argument("--index-profile", choices=PROFILES)
    compare.add_argument("--protocol", choices=PROTOCOLS)
    compare.add_argument("--tech", action="append", default=[], metavar="NAME=VALUE[,NAME=VALUE]")
    compare.add_argument("--groups", default="C,B")
    compare.add_argument("--small-window", type=int, default=SMALL_WINDOW)
    compare.add_argument("--big-window", type=int, default=BIG_WINDOW)
    compare.add_argument("--budget-usd", type=float, required=True)
    compare.add_argument("--test-command", default="")
    compare.add_argument("--answer-format", default="")
    compare.add_argument("--job-dir", type=Path)
    compare.add_argument("--concurrency", type=int, default=2)
    compare.add_argument("--rlm-local", action="store_true", help="use the local RLM subprocess for trusted runs")
    compare.add_argument("--rlm-batch", action="store_true", help="enable bounded parallel RLM sub-calls")
    compare.add_argument("--confirm-cost", action="store_true")
    compare.add_argument("--env-file", type=Path, default=Path(".env"))
    compare.set_defaults(handler=_compare)
    portal = subparsers.add_parser("portal", help="serve the live comparison portal")
    commands = portal.add_subparsers(dest="portal_command", required=True)
    serve = commands.add_parser("serve", help="serve the portal and comparison API")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8765)
    serve.add_argument("--jobs-dir", type=Path)
    serve.add_argument("--max-usd", type=float, default=3.0)
    serve.add_argument("--allow-remote", action="store_true")
    serve.add_argument("--env-file", type=Path, default=Path(".env"))
    serve.set_defaults(handler=_serve)


def _compare(args: argparse.Namespace) -> int:
    prompt = args.prompt
    if args.prompt_file is not None:
        path = args.prompt_file.resolve()
        if any(excluded(part) for part in (*args.prompt_file.parts, *path.parts)):
            raise ValueError("Provide the prompt in a separate file")
        prompt = path.read_text(encoding="utf-8")
    fields = {key: getattr(args, key) for key in CompareSpec.__dataclass_fields__ if key != "techniques"}
    spec = CompareSpec.parse({**fields, "prompt": prompt, "techniques": Techniques.from_flags(args.tech)})
    if not args.confirm_cost:
        try:
            print(json.dumps(estimate(spec), ensure_ascii=False, indent=2))
        except (OSError, ValueError) as exc:
            raise ValueError(Redactor(None).text(str(exc))) from None
        return 0
    runtime = _runtime(args.env_file)
    if "R" in spec.groups:
        runtime = replace(runtime, rlm=configured_runner(local=args.rlm_local, batch=args.rlm_batch))
    job = ComparisonJob(spec, args.job_dir, runtime=runtime)
    report = job.run()
    if report["error"]:
        print(report["error"])
    print(job.path / "report.md")
    return {"completed": 0, "cancelled": 130, "budget_exhausted": 3}.get(report["status"], 1)


def _runtime(env_file: Path) -> CompareRuntime:
    """Same key lookup as `ases run`: the env file first, then the environment."""
    from ases.cli import _key_from_file

    runtime = CompareRuntime.from_env()
    key = _key_from_file(env_file)
    return replace(runtime, api_key=key) if key else runtime


def _serve(args: argparse.Namespace) -> int:
    from ases.portal import make_server

    with make_server(args.host, args.port, jobs_dir=args.jobs_dir, max_usd=args.max_usd,
                     allow_remote=args.allow_remote, runtime=_runtime(args.env_file)) as server:
        host = f"[{args.host}]" if ":" in args.host else args.host
        print(f"ASES portal at http://{host}:{server.server_port}", flush=True)
        server.serve_forever()
    return 0
