"""CLI entry points for comparing repositories and serving the portal."""

import argparse
import json
from dataclasses import replace
from pathlib import Path

from ases.agents.kernels import add_kernel_args
from ases.compare import CompareSpec, ComparisonJob, estimate
from ases.compare.engine import CompareRuntime
from ases.compare.spec import BIG_WINDOW, SMALL_WINDOW
from ases.core.messages import PROTOCOLS
from ases.core.techniques import SPLIT_MODES, Techniques
from ases.knowledge import PROFILES
from ases.model_options import add_model_args, profile_from_args
from ases.models import ModelProfile
from ases.privacy import SecretRedactor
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
    compare.add_argument("--split", choices=SPLIT_MODES, help="alias for --tech split=…")
    compare.add_argument("--tech", action="append", default=[], metavar="NAME=VALUE[,NAME=VALUE]")
    compare.add_argument("--groups", default="C,B")
    compare.add_argument("--small-window", type=int, default=SMALL_WINDOW)
    compare.add_argument("--big-window", type=int, default=BIG_WINDOW)
    compare.add_argument("--budget-usd", "--budget", type=float, required=True)
    compare.add_argument("--test-command", default="")
    compare.add_argument("--answer-format", default="")
    compare.add_argument("--job-dir", type=Path)
    compare.add_argument("--concurrency", type=int, default=2)
    compare.add_argument("--rlm-local", action="store_true", help="use the local RLM subprocess for trusted runs")
    compare.add_argument("--rlm-batch", action="store_true", help="enable bounded parallel RLM sub-calls")
    compare.add_argument("--confirm-cost", action="store_true")
    compare.add_argument("--env-file", type=Path, default=Path(".env"))
    add_model_args(compare)
    add_kernel_args(compare)
    compare.set_defaults(handler=_compare, model_config=None)
    portal = subparsers.add_parser("portal", help="serve the local task portal")
    commands = portal.add_subparsers(dest="portal_command", required=True)
    serve = commands.add_parser("serve", help="serve the portal and comparison API")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8765)
    serve.add_argument("--open", action="store_true", help="open the task page after the portal is listening")
    serve.add_argument("--jobs-dir", type=Path)
    serve.add_argument("--max-usd", type=float, default=3.0)
    serve.add_argument("--allow-remote", action="store_true")
    serve.add_argument("--eval-base-url", help="external evaluation platform (or ASES_EVAL_BASE_URL)")
    serve.add_argument("--env-file", type=Path, default=Path(".env"))
    add_model_args(serve)
    add_kernel_args(serve)
    serve.set_defaults(handler=_serve)


def _compare(args: argparse.Namespace) -> int:
    profile = profile_from_args(args)
    runtime = (_runtime(args.env_file, profile) if args.confirm_cost
               else replace(CompareRuntime.from_env(profile), env_file=args.env_file))
    redact = runtime.redactor()
    try:
        return _compare_repository(args, runtime)
    except (OSError, ValueError) as exc:
        raise ValueError(redact.text(str(exc))) from None


def _compare_repository(args: argparse.Namespace, runtime: CompareRuntime) -> int:
    prompt = args.prompt
    if args.prompt_file is not None:
        path = args.prompt_file.resolve()
        if path in runtime.private_paths() or any(excluded(part) for part in (*args.prompt_file.parts, *path.parts)):
            raise ValueError("Provide the prompt in a separate file")
        prompt = path.read_text(encoding="utf-8")
    fields = {key: getattr(args, key) for key in CompareSpec.__dataclass_fields__ if key != "techniques"}
    techniques = Techniques.from_flags(args.tech).with_aliases(split=args.split)
    spec = CompareSpec.parse({**fields, "prompt": prompt, "techniques": techniques})
    if not args.confirm_cost:
        result = estimate(spec, runtime.profile, omit=runtime.private_paths())
        print(json.dumps(runtime.redactor().json(result), ensure_ascii=False, indent=2))
        return 0
    runtime = replace(runtime, rlm_local=args.rlm_local, rlm_batch=args.rlm_batch)
    job = ComparisonJob(spec, args.job_dir, runtime=runtime)
    report = job.run()
    if report["error"]:
        print(report["error"])
    redact = SecretRedactor(runtime.api_key, base_url=runtime.endpoint, header_values=runtime.profile.headers().values())
    print(redact.text(str(job.path / "report.md")))
    return {"completed": 0, "cancelled": 130, "budget_exhausted": 3}.get(report["status"], 1)


def _runtime(env_file: Path, profile: ModelProfile | None = None) -> CompareRuntime:
    """Same key lookup as `ases run`: the env file first, then the environment."""
    return CompareRuntime.from_env(profile, env_file=env_file)


def _serve(args: argparse.Namespace) -> int:
    from ases.portal import make_server

    runtime = replace(_runtime(args.env_file, profile_from_args(args)), kernel=args.kernel, isolation=args.isolation,
                      sandbox_tests=args.sandbox_tests)
    with make_server(args.host, args.port, jobs_dir=args.jobs_dir, max_usd=args.max_usd,
                     allow_remote=args.allow_remote, runtime=runtime, models_file=args.models_file,
                     eval_base_url=args.eval_base_url, auto_connect=True) as server:
        host = f"[{args.host}]" if ":" in args.host else args.host
        address = f"http://{host}:{server.server_port}"
        print(f"ASES portal at {address}", flush=True)
        if args.open:
            import webbrowser
            webbrowser.open(address + "/#launch")
        server.serve_forever()
    return 0
