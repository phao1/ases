"""Portable, verified bundles of completed and partial ASES run results."""

from __future__ import annotations

import json
import re
import stat
import zipfile
from collections import Counter
from collections.abc import Iterator, Sequence
from contextlib import contextmanager, nullcontext, suppress
from dataclasses import asdict, dataclass
from hashlib import sha256
from pathlib import Path, PurePosixPath
from tempfile import NamedTemporaryFile, TemporaryDirectory
from typing import Any, BinaryIO
from zlib import error as ZlibError

from ases import __version__, config, platform

from . import logs
from .paths import PathTree, absolute, discover, owner, referenced_tasks, result_name, safe_parts, source_allowed
from .privacy import Redactions, configured_keys
from .summary import summarize

MAX_TOTAL_SIZE = 2_000_000_000
MAX_RATIO = 1000
_CHUNK = 1024 * 1024
_VERSION = 1
_MANIFEST = "manifest.json"
_DIGEST = re.compile(r"[0-9a-f]{64}")
_LINE_COUNTS = {
    "results.jsonl": "results", "tasks.jsonl": "tasks", "ledger.jsonl": "ledger", "events.jsonl": "events",
}
_TASK_FIELDS = {"id", "type", "repo_seed", "repo_tokens", "prompt"}


@dataclass(frozen=True)
class ExportResult:
    files: int
    redactions: Counter[str]


@dataclass(frozen=True)
class _File:
    size: int
    sha256: str


class _Writer:
    def __init__(self, file: BinaryIO | None, limit: int) -> None:
        self.file, self.limit = file, limit
        self.size = self.lines = 0
        self.digest = sha256()

    def write(self, chunk: bytes) -> int:
        self.size += len(chunk)
        if self.size > self.limit:
            raise ValueError("Result archive exceeds the size limit")
        self.digest.update(chunk)
        self.lines += chunk.count(b"\n")
        if self.file is not None:
            self.file.write(chunk)
        return len(chunk)

    def metadata(self) -> _File:
        return _File(self.size, self.digest.hexdigest())


@contextmanager
def _regular_file(path: Path) -> Iterator[BinaryIO]:
    if not source_allowed(path):
        raise ValueError("Expected a regular file outside private directories")
    with platform.open_regular(path) as stream:
        yield stream


def _encode(value: Any) -> bytes:
    return (json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n").encode("ascii")


def _record(raw: bytes, label: str) -> dict:
    try:
        value = json.loads(raw.decode("utf-8-sig"))
        if isinstance(value, dict):
            return value
    except (ValueError, RecursionError):
        pass
    raise ValueError(f"Expected a valid JSON object in {label}")


def _copy(source: BinaryIO, output: BinaryIO | _Writer) -> None:
    while chunk := source.read(_CHUNK):
        output.write(chunk)


def _log_text(source: BinaryIO, output: BinaryIO, redact: Redactions | None) -> None:
    if redact is None:
        _copy(source, output)
        return
    for line in source:
        value = line.decode("utf-8", errors="replace")
        try:
            data = json.loads(value)
        except (ValueError, RecursionError):
            output.write(redact.text(value).encode("utf-8"))
        else:
            output.write(_encode(redact.json(data)))


def _write_artifact(source: BinaryIO, output: _Writer, name: str, redact: Redactions | None,
                    summary: bool, cached: dict | None) -> None:
    path = PurePosixPath(name)
    suffix = path.suffix.casefold()

    def clean(record: dict) -> dict:
        value = redact.json(record) if redact is not None else record
        return summarize(value) if summary else value

    if path.name == "pi-logs.tgz":
        logs.repack(source, output, MAX_TOTAL_SIZE, lambda stream, target: _log_text(stream, target, redact),
                    (lambda names: redact.archive_names(names, log_files=True))
                    if redact is not None else (lambda names: {name: name for name in names}))
    elif suffix == ".jsonl":
        for number, line in enumerate(source, 1):
            if not line.strip():
                continue
            record = _record(line, f"{path.name if path.name in _LINE_COUNTS else 'JSONL artifact'} row {number}")
            task = path.name == "tasks.jsonl" and path.parent.name != "handoffs"
            if task and not _TASK_FIELDS.issubset(record):
                raise ValueError(f"Invalid benchmark task in tasks.jsonl row {number}")
            value = clean(record)
            if task and summary:
                value["prompt"] = ""  # Task requires a prompt field even when only reporting.
            output.write(_encode(value))
    elif suffix == ".json":
        record = clean(cached if cached is not None else _record(source.read(), "JSON artifact"))
        if path.name == "exp.json":
            record["tasks"] = "tasks.jsonl"
        output.write(_encode(record))
    elif redact is None:
        _copy(source, output)
    else:
        try:
            value = source.read().decode("utf-8")
        except UnicodeError:
            raise ValueError("A report is not UTF-8 text. Use --summary-only to export its metrics.") from None
        output.write(redact.text(value).encode("utf-8"))


def _settings(files: dict[str, Path], runs: Path) -> dict[str, dict]:
    settings = {}
    for name, path in sorted(files.items()):
        if path.name in {"exp.json", "job.json", "report.json"}:
            with _regular_file(path) as stream:
                settings[name] = _record(stream.read(), path.name)
            if path.name == "exp.json":
                tasks_name = str(PurePosixPath(name).with_name("tasks.jsonl"))
                tasks = referenced_tasks(path.parent, settings[name].get("tasks"), config.REPO_ROOT, runs)
                if tasks is not None:
                    files[tasks_name] = tasks
    return settings


def _count(counts: dict[str, dict[str, int]], name: str, lines: int) -> None:
    folder = counts.setdefault(owner(name), dict.fromkeys(("files", *_LINE_COUNTS.values(), "handoffs"), 0))
    folder["files"] += 1
    basename = name.rsplit("/", 1)[-1]
    if name.split("/")[-2:-1] == ["handoffs"]:
        folder["handoffs"] += lines
    elif basename in _LINE_COUNTS:
        folder[_LINE_COUNTS[basename]] += lines


def _commit() -> str | None:
    try:
        revision = platform.run_git("rev-parse", "--verify", "HEAD", cwd=config.REPO_ROOT,
                                    capture_output=True, encoding="utf-8", errors="replace").stdout.strip()
    except OSError:
        return None
    return revision if re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", revision) else None


def _zip_files(out: Path, files: dict[str, Path]) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=out.parent, prefix=".ases-export-", delete=False) as file:
        temporary = Path(file.name)
        try:
            with zipfile.ZipFile(file, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=1) as archive:
                for name, path in sorted(files.items()):
                    # open() uses ZipInfo's fixed default timestamp for a string name.
                    with path.open("rb") as source, archive.open(name, "w") as destination:
                        _copy(source, destination)
                _limits(archive.infolist())
            file.close()
            platform.atomic_replace(temporary, out)
        finally:
            file.close()
            temporary.unlink(missing_ok=True)


def export_results(out: Path | None, sources: Sequence[Path] = (), *, runs: Path = Path("runs"),
                   with_logs: bool = False, summary_only: bool = False, sanitize: bool = True,
                   check: bool = False) -> ExportResult:
    runs = absolute(runs)
    files = discover(sources, runs, with_logs=with_logs and not summary_only)
    if summary_only:
        files = {name: path for name, path in files.items()
                 if path.suffix.casefold() in {".json", ".jsonl"}}
    settings = _settings(files, runs)
    redact = Redactions(key for record in settings.values() for key in configured_keys(record)) if sanitize or check else None
    names = redact.archive_names(files) if redact is not None else {name: name for name in files}
    tree = PathTree()
    tree.add((_MANIFEST,))
    for name in names.values():
        tree.add(safe_parts(name))
    if not check:
        if out is None:
            raise ValueError("--out is required for export")
        out = absolute(out)
        if out in files.values() or not source_allowed(out):
            raise ValueError("Choose an output path separate from the run artifacts")

    counts: dict[str, dict[str, int]] = {}
    manifest_files = {}
    total = 0
    with TemporaryDirectory(prefix="ases-results-") as temp:
        staged = {}
        for index, (original, name) in enumerate(sorted(names.items())):
            path = Path(temp) / str(index)
            with _regular_file(files[original]) as source, (nullcontext() if check else path.open("wb")) as target:
                output = _Writer(target, MAX_TOTAL_SIZE - total)
                _write_artifact(source, output, original, redact, summary_only, settings.get(original))
            if not check:
                staged[name] = path
            total += output.size
            manifest_files[name] = asdict(output.metadata())
            _count(counts, name, output.lines)
        if not check:
            manifest = Path(temp) / _MANIFEST
            manifest.write_bytes(_encode({
                "format_version": _VERSION, "tool": {"version": __version__, "commit": _commit()},
                "files": manifest_files, "experiments": counts,
            }))
            _zip_files(out, staged | {_MANIFEST: manifest})
    return ExportResult(len(files), redact.counts if redact is not None else Counter())


def _limits(infos: Sequence[zipfile.ZipInfo]) -> None:
    if sum(info.file_size for info in infos) > MAX_TOTAL_SIZE:
        raise ValueError("Result archive exceeds the 2 GB size limit")
    if any(info.file_size > MAX_RATIO * info.compress_size for info in infos):
        raise ValueError("Result archive exceeds the 1000:1 compression ratio limit")


def _inventory(archive: zipfile.ZipFile) -> dict[str, zipfile.ZipInfo]:
    infos = archive.infolist()
    _limits(infos)
    tree = PathTree()
    inventory = {}
    for info in infos:
        name = info.orig_filename
        parts = safe_parts(name)
        tree.add(parts)
        if (name != info.filename or info.external_attr & 0x10
                or stat.S_IFMT(info.external_attr >> 16) not in (0, stat.S_IFREG)):
            raise ValueError("Archive members must be regular files (symlinks are forbidden)")
        if name != _MANIFEST and not result_name(parts):
            raise ValueError("Unexpected file name in result archive")
        if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED) or info.flag_bits & 1:
            raise ValueError("Unsupported compression or encryption in result archive")
        inventory[name] = info
    if _MANIFEST not in inventory:
        raise ValueError("Result archive is missing manifest.json")
    return inventory


def _unique_fields(pairs: list[tuple[str, Any]]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate field in result manifest")
    return result


def _manifest(data: bytes, inventory: dict[str, zipfile.ZipInfo]) -> dict:
    try:
        manifest = json.loads(data.decode("utf-8"), object_pairs_hook=_unique_fields)
    except (ValueError, RecursionError) as exc:
        raise ValueError("Invalid result manifest") from exc
    if (not isinstance(manifest, dict) or type(manifest.get("format_version")) is not int
            or manifest["format_version"] != _VERSION):
        raise ValueError("Unsupported result manifest version")
    tool, files = manifest.get("tool"), manifest.get("files")
    if (not isinstance(tool, dict) or not isinstance(tool.get("version"), str) or "commit" not in tool
            or tool["commit"] is not None and not isinstance(tool["commit"], str)
            or not isinstance(files, dict) or files.keys() != inventory.keys() - {_MANIFEST}):
        raise ValueError("Result manifest does not match the archive inventory")
    for name, metadata in files.items():
        if (not isinstance(metadata, dict) or type(metadata.get("size")) is not int
                or metadata["size"] != inventory[name].file_size
                or not isinstance(metadata.get("sha256"), str) or not _DIGEST.fullmatch(metadata["sha256"])):
            raise ValueError("Invalid file size or SHA-256 in result manifest")
    return manifest


def import_results(archive_path: Path, into: Path) -> Path:
    destination = absolute(into)
    if not source_allowed(destination) or destination.exists():
        raise FileExistsError("Import destination already exists or uses a symlink or private path")
    try:
        with _regular_file(absolute(archive_path)) as source, zipfile.ZipFile(source) as archive:
            inventory = _inventory(archive)
            size_cap = 4096 + sum(1024 + len(name.encode("utf-8")) * 16 for name in inventory if name != _MANIFEST)
            if inventory[_MANIFEST].file_size > size_cap:
                raise ValueError("Result manifest is too large for its inventory")
            manifest_bytes = archive.read(inventory[_MANIFEST])
            manifest = _manifest(manifest_bytes, inventory)
            destination.parent.mkdir(parents=True, exist_ok=True)
            with TemporaryDirectory(dir=destination.parent, prefix=".ases-import-") as temp:
                staged = Path(temp)
                _extract(archive, inventory, manifest, staged)
                (staged / _MANIFEST).write_bytes(manifest_bytes)
                if platform.WINDOWS:
                    # Windows rename fails atomically if another import already claimed the destination.
                    staged.rename(destination)
                else:
                    # Claim the name before publishing the verified tree, including during concurrent imports.
                    destination.mkdir(mode=0o700)
                    try:
                        platform.atomic_replace(staged, destination)
                    except BaseException:
                        with suppress(OSError):
                            destination.rmdir()
                        raise
    except (zipfile.BadZipFile, zipfile.LargeZipFile, NotImplementedError, RuntimeError, EOFError, ZlibError) as exc:
        raise ValueError("Invalid result ZIP archive") from exc
    return into


def _extract(archive: zipfile.ZipFile, inventory: dict[str, zipfile.ZipInfo], manifest: dict, staged: Path) -> None:
    counts: dict[str, dict[str, int]] = {}
    nested_size = 0
    for name, expected in manifest["files"].items():
        path = staged / name
        path.parent.mkdir(parents=True, exist_ok=True)
        with archive.open(inventory[name]) as source, path.open("xb") as file:
            output = _Writer(file, expected["size"])
            _copy(source, output)
        if asdict(output.metadata()) != expected:
            raise ValueError("File SHA-256 or size does not match the result manifest")
        if path.name == "exp.json":
            record = _record(path.read_bytes(), "exp.json")
            if record.get("tasks", "tasks.jsonl") != "tasks.jsonl":
                raise ValueError("Archived experiments must reference their bundled tasks.jsonl")
        if path.name == "pi-logs.tgz":
            with path.open("rb") as file:
                nested_size += logs.verify(file, min(MAX_TOTAL_SIZE - nested_size, expected["size"] * MAX_RATIO))
        _count(counts, name, output.lines)
    if _encode(manifest.get("experiments")) != _encode(counts):
        raise ValueError("Experiment counts do not match the result manifest")
