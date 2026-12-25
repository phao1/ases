"""Command line entry point for ASES.

Call register(name, help, add_args_fn, handler_fn) before main() to add a command.
The argument setup function receives the command parser. The handler receives
the parsed namespace and returns an exit code or None for success.
"""

import argparse
import json
import sys
from collections.abc import Callable, Sequence
from dataclasses import asdict
from pathlib import Path

from ases import config, platform
from ases.gateway.proxy import serve
from ases.ledger import Ledger
from ases.model_options import add_model_args, profile_from_args, read_key

_AddArgs = Callable[[argparse.ArgumentParser], None]
_Handler = Callable[[argparse.Namespace], int | None]
_commands: list[tuple[str, str, _AddArgs, _Handler]] = []


def register(name: str, help: str, add_args_fn: _AddArgs, handler_fn: _Handler) -> None:
    _commands.append((name, help, add_args_fn, handler_fn))


def _ledger_arg(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--ledger", type=Path, default=config.RUNS_DIR / "ledger.jsonl")


def _proxy_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--port", type=int, default=config.PROXY_PORT)
    parser.add_argument("--env-file", type=Path, default=Path(".env"))
    _ledger_arg(parser)
    parser.add_argument("--budget", type=float, default=config.Budget().total_usd, metavar="USD")
    parser.add_argument("--think", action="store_true", help="Allow model thinking")
    add_model_args(parser)


def _proxy(args: argparse.Namespace) -> int:
    profile = profile_from_args(args)
    key = read_key(profile, args.env_file)
    if profile.needs_key and not key:
        print(f"{profile.api_key_env or 'A key file'} is required to start the proxy.", file=sys.stderr)
        return 2
    serve(args.port, key, Ledger(args.ledger), args.budget, no_think=not args.think, profile=profile)
    return 0


def _ledger_args(parser: argparse.ArgumentParser) -> None:
    _ledger_arg(parser)
    parser.add_argument("--run", metavar="RUN_ID")


def _ledger(args: argparse.Namespace) -> int:
    ledger = Ledger(args.ledger)
    result = {"total_cost_usd": ledger.total_cost()} if args.run is None else ledger.summary(args.run)
    print(json.dumps(result))
    return 0


def _context_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--root", type=Path, required=True, help="State or experiment directory")
    parser.add_argument("--archive", required=True)
    parser.add_argument("--address", required=True)
    parser.add_argument("--page", type=int, help="Explicitly expand one page of redacted text (1-based)")


def _context(args: argparse.Namespace) -> int:
    from ases.context import Archive, page_text
    try:
        row = Archive.read(args.root, args.archive, args.address)
        text = row.pop("content")
        if args.page is not None:
            row["page"] = args.page
            row["text"] = page_text(text, args.page, 768)
        print(json.dumps(row, ensure_ascii=False))
        return 0
    except (OSError, KeyError, ValueError):
        print("Context segment or page unavailable", file=sys.stderr)
        return 2


def _formal_report_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--protocol", required=True, type=Path)
    parser.add_argument("--root", required=True, type=Path)


def _formal_report(args: argparse.Namespace) -> None:
    from ases.bench.formal import formal_report
    from ases.bench.protocol import load_protocol
    from ases.bench.report import write_markdown

    report = formal_report(load_protocol(args.protocol), args.root)
    write_markdown(args.root / "formal-report.md", report)
    print(report, end="")


def _index_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("root", type=Path, nargs="?", default=Path("."), help="Repository root")
    parser.add_argument("--repo", "--workdir", type=Path, help="Repository root")
    parser.add_argument("--include-tests", action="store_true")


def _regions_args(parser: argparse.ArgumentParser) -> None:
    _index_args(parser)
    parser.add_argument("--cap-tokens", type=int, default=5500, help="Token capacity per region")


def _index(args: argparse.Namespace) -> None:
    from ases.index import codegraph, partition

    root = args.repo or args.root
    if not root.is_dir():
        raise ValueError(f"Repository directory does not exist: {root}")
    graph = codegraph.build(root, include_tests=args.include_tests)
    if args.command == "regions":
        regions = partition.regions(graph, cap_tokens=args.cap_tokens)
        print(json.dumps([asdict(region) for region in regions], ensure_ascii=False))
    else:
        print(graph.to_json())


register("context", "Inspect a local context segment", _context_args, _context)
register("proxy", "Run the metering gateway", _proxy_args, _proxy)
register("ledger", "Report gateway usage and cost", _ledger_args, _ledger)
register("formal-report", "Evaluate a formal ECC protocol", _formal_report_args, _formal_report)
register("index", "Print the repository code graph as JSON", _index_args, _index)
register("regions", "Print the repository regions as JSON", _regions_args, _index)


def main(argv: Sequence[str] | None = None) -> int:
    if platform.WINDOWS:
        for stream in (sys.stdout, sys.stderr):
            if reconfigure := getattr(stream, "reconfigure", None):
                reconfigure(encoding="utf-8", errors="replace", newline="\n")
    parser = argparse.ArgumentParser(prog="ases")
    subparsers = parser.add_subparsers(dest="command", required=True)
    for name, help_text, add_args, handler in _commands:
        subparser = subparsers.add_parser(name, help=help_text)
        add_args(subparser)
        subparser.set_defaults(handler=handler)
    from ases import cli_archive, cli_compare, cli_doctor, cli_eval, cli_models, cli_solve, eval_agent
    from ases.bench import ablation, cli_bench, cli_formal, cli_run, fidelity, suites
    cli_bench.register(subparsers)
    cli_run.register(subparsers)
    cli_formal.register(subparsers)
    suites.register(subparsers)
    ablation.register(subparsers)
    fidelity.register(subparsers)
    cli_solve.register(subparsers)
    cli_compare.register(subparsers)
    cli_models.register(subparsers)
    cli_doctor.register(subparsers)
    cli_archive.register(subparsers)
    cli_eval.register(subparsers)
    eval_agent.register(subparsers, "agent")
    args = parser.parse_args(argv)
    try:
        return args.handler(args) or 0
    except (ValueError, OSError) as exc:
        parser.exit(2, f"ases: {exc}\n")
    except KeyboardInterrupt:
        return 130
