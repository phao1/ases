"""Command line entry point for ASES.

Call register(name, help, add_args_fn, handler_fn) before main() to add a command.
The argument setup function receives the command parser. The handler receives
the parsed namespace and returns an exit code or None for success.
"""

import argparse
import json
import os
import sys
from collections.abc import Callable, Sequence
from dataclasses import asdict
from pathlib import Path

from ases import config
from ases.gateway.proxy import serve
from ases.ledger import Ledger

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


def _key_from_file(path: Path) -> str | None:
    key = None
    try:
        with path.open(encoding="utf-8") as file:
            for line in file:
                name, sep, value = line.partition("=")
                if sep and name.strip() == "DEEPSEEK_API_KEY":
                    key = value.strip()
                    if len(key) >= 2 and key[0] in ('"', "'") and key[0] == key[-1]:
                        key = key[1:-1]
    except FileNotFoundError:
        pass
    return key


def _proxy(args: argparse.Namespace) -> int:
    try:
        key = _key_from_file(args.env_file) or os.environ.get("DEEPSEEK_API_KEY")
    except (OSError, UnicodeError):
        print("Unable to read the proxy environment file.", file=sys.stderr)
        return 2
    if not key:
        print("DEEPSEEK_API_KEY is required to start the proxy.", file=sys.stderr)
        return 2
    serve(args.port, key, Ledger(args.ledger), args.budget, no_think=not args.think)
    return 0


def _ledger_args(parser: argparse.ArgumentParser) -> None:
    _ledger_arg(parser)
    parser.add_argument("--run", metavar="RUN_ID")


def _ledger(args: argparse.Namespace) -> int:
    ledger = Ledger(args.ledger)
    result = {"total_cost_usd": ledger.total_cost()} if args.run is None else ledger.summary(args.run)
    print(json.dumps(result))
    return 0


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


register("proxy", "Run the metering gateway", _proxy_args, _proxy)
register("ledger", "Report gateway usage and cost", _ledger_args, _ledger)
register("formal-report", "Evaluate a formal ECC protocol", _formal_report_args, _formal_report)
register("index", "Print the repository code graph as JSON", _index_args, _index)
register("regions", "Print the repository regions as JSON", _regions_args, _index)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="ases")
    subparsers = parser.add_subparsers(dest="command", required=True)
    for name, help_text, add_args, handler in _commands:
        subparser = subparsers.add_parser(name, help=help_text)
        add_args(subparser)
        subparser.set_defaults(handler=handler)
    from ases import cli_compare, cli_solve
    from ases.bench import cli_bench, cli_run, fidelity
    cli_bench.register(subparsers)
    cli_run.register(subparsers)
    fidelity.register(subparsers)
    cli_solve.register(subparsers)
    cli_compare.register(subparsers)
    args = parser.parse_args(argv)
    try:
        return args.handler(args) or 0
    except (ValueError, OSError) as exc:
        parser.exit(2, f"ases: {exc}\n")
    except KeyboardInterrupt:
        return 130
