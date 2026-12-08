"""Command-line entry points for transferring run results."""

import argparse
import os
from pathlib import Path

from ases.result_archive import export_results, import_results


def register(subparsers: argparse._SubParsersAction) -> None:
    export = subparsers.add_parser("export", help="bundle run results for transfer")
    export.add_argument("--out", type=Path, help="destination ZIP (required unless checking)")
    export.add_argument("--with-logs", action="store_true", help="include Pi log archives")
    export.add_argument("--summary-only", action="store_true", help="keep only identifiers, outcomes and metrics")
    export.add_argument("--no-sanitize", action="store_true", help="keep original text in exported artifacts")
    export.add_argument("--check", action="store_true", help="scan for redactions without writing a ZIP")
    export.add_argument("paths", type=Path, nargs="*", metavar="PATH", help="results to bundle (default: runs/)")
    export.set_defaults(handler=_export)

    restore = subparsers.add_parser("import", help="verify and unpack a result bundle")
    restore.add_argument("archive", type=Path, metavar="ZIP")
    restore.add_argument("--into", type=Path, help="new destination directory under runs/imported/ by default")
    restore.set_defaults(handler=_import)


def _runs() -> Path:
    return Path(os.environ.get("ASES_RUNS_DIR", "runs"))


def _export(args: argparse.Namespace) -> int:
    if args.out is None and not args.check:
        raise ValueError("--out is required for export")
    result = export_results(args.out, args.paths, runs=_runs(), with_logs=args.with_logs,
                            summary_only=args.summary_only, sanitize=not args.no_sanitize, check=args.check)
    if args.check:
        if result.redactions:
            counts = ", ".join(f"{kind} ({count})" for kind, count in sorted(result.redactions.items()))
            print(f"Potential redactions found in {result.files} scanned artifacts ({counts}).")
            return 1
        print(f"No suspicious content found in {result.files} scanned artifacts.")
    else:
        print(f"Exported {result.files} files to {args.out}")
    return 0


def _import(args: argparse.Namespace) -> None:
    into = args.into
    if into is None:
        stem = args.archive.stem
        if stem in {"", ".", ".."}:
            raise ValueError("Use --into with this archive name")
        into = _runs() / "imported" / stem
    print(import_results(args.archive, into))
