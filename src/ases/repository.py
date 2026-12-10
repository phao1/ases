"""Copy and read user repository snapshots without following external links."""

import shutil
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

from ases import platform, tokens
from ases.bench.real import tree_sha256 as _tree_sha256
from ases.java_source import JavaPaths, is_java_config, read_java
from ases.models import LOCAL_MODELS
from ases.paths import repo_relative, windows_filename

MAX_SOURCE_BYTES = 200_000
_EXCLUDED = {".git", "__pycache__", "node_modules", ".venv", ".pytest_cache", LOCAL_MODELS, "eval-platform.json"}
_SOURCE_EXTENSIONS = set("""
    .asm .astro .bash .c .cc .cfg .clj .cmake .conf .cpp .cs .css .csv .cxx .dart .el .erb .ex .exs
    .fs .go .gradle .graphql .groovy .h .hpp .hs .htm .html .ini .java .jinja .jl .js .json .jsonc
    .jsx .kt .kts .less .lhs .lua .m .md .mdx .mm .mjs .ml .mli .nim .nix .php .pl .pm .proto
    .ps1 .py .pyi .pyx .r .rb .rs .rst .sass .scala .scm .scss .sh .sln .sql .svelte .swift
    .tf .toml .ts .tsx .txt .v .vue .xml .yaml .yml .zig .zsh
""".split())
_SOURCE_NAMES = {"cmakelists.txt", "dockerfile", "gemfile", "license", "makefile", "readme", "rakefile", "go.mod"}


def excluded(name: str) -> bool:
    folded = name.casefold()
    return ((folded if platform.WINDOWS else name) in _EXCLUDED or folded == ".env"
            or folded.startswith((".env.", ".eval-platform.json.")))


def repo_path(root: Path, name: str, *, omit: tuple[Path, ...] = ()) -> Path | None:
    relative = repo_relative(name)
    if relative is None or any(excluded(part) for part in relative.parts):
        return None
    try:
        root = root.resolve()
        path = (root / relative).resolve()
    except (OSError, RuntimeError, ValueError):
        return None
    if (path.is_relative_to(root) and not any(excluded(part) for part in path.relative_to(root).parts)
            and not any(path.is_relative_to(private) for private in omit)):
        return path
    return None


def tree_sha256(root: Path) -> str:
    return _tree_sha256(root, allow_directory_links=True)


def copy_snapshot(source: Path, dest: Path, *, omit: tuple[Path, ...] = ()) -> None:
    """Keep relative in-tree links. Exclude private and generated paths before copying bytes."""
    source = source.resolve(strict=True)
    target_dir = dest.resolve()
    if target_dir.is_relative_to(source) and not any(target_dir.is_relative_to(path) for path in omit):
        raise ValueError("The snapshot destination must be outside the source tree")

    def ignore(directory: str, names: list[str]) -> set[str]:
        parent = Path(directory)
        result = set()
        for name in names:
            path = parent / name
            if excluded(name) or path in omit or path.is_junction() or platform.WINDOWS and not windows_filename(name):
                result.add(name)
            elif path.is_symlink():
                target = path.resolve()
                if path.readlink().anchor or not target.is_relative_to(source):
                    raise ValueError(f"Repository link leaves the source tree: {path.relative_to(source).as_posix()}")
                if (any(excluded(part) for part in target.relative_to(source).parts)
                        or any(target.is_relative_to(folder) for folder in omit)):
                    result.add(name)
        return result

    shutil.copytree(source, dest, symlinks=True, ignore=ignore)


def repo_files(root: Path, *, omit: tuple[Path, ...] = ()) -> Iterator[Path]:
    """Yield relative file and link paths, including directory links, in a stable order."""
    paths = []
    for directory, dirs, files in root.walk():
        if platform.WINDOWS:
            dirs[:] = list(filter(windows_filename, dirs))
            files = list(filter(windows_filename, files))
        dirs[:] = [name for name in dirs if not excluded(name) and directory / name not in omit
                   and not (directory / name).is_junction()]
        paths.extend((directory / name).relative_to(root) for name in files
                     if not excluded(name) and directory / name not in omit)
    yield from sorted(paths, key=Path.as_posix)


def is_source(path: Path) -> bool:
    return path.suffix.lower() in _SOURCE_EXTENSIONS or path.name.lower() in _SOURCE_NAMES


def source_documents(root: Path, *, omit: tuple[Path, ...] = (),
                     for_grep: bool = False, code_only: bool = False,
                     select: Callable[[Path], bool] | None = None) -> Iterator[tuple[Path, str | None]]:
    """Yield source documents and identify the files that were skipped."""
    java = JavaPaths(root)
    paths = list(repo_files(root, omit=omit))
    if code_only:
        paths = [path for path in paths if not any(part.startswith(".") for part in path.parts)]
    java_configs = for_grep and any(path.suffix == ".java" and java.allowed(path, include_tests=True)
                                   and not (root / path).is_symlink() for path in paths)
    for relative in paths:
        if select is not None and not select(relative):
            continue
        path = root / relative
        content = None
        java_file = path.suffix == ".java"
        java_config = java_configs and is_java_config(path)
        if (java_file or java_config) and not java.allowed(relative, include_tests=True):
            continue
        source = path.suffix in {".py", ".java"} if code_only else is_source(path)
        try:
            if ((source or java_config) and not path.is_symlink() and path.is_file()
                    and (code_only or for_grep and java_file or path.stat().st_size <= MAX_SOURCE_BYTES)):
                if java_file or java_config:
                    content = read_java(path)
                elif code_only:
                    content = path.read_text(encoding="utf-8", errors="replace")
                else:
                    content = path.read_text(encoding="utf-8-sig")
                if "\0" in content:
                    content = None
        except UnicodeError:
            pass
        except OSError:
            if not for_grep:
                raise
        yield relative, content


@dataclass(frozen=True)
class SourceScan:
    repo_tokens: int
    prompt_tokens: int
    skipped_files: list[str]
    content: str | None


def scan_sources(root: Path, prompt: str = "", *, limit: int | None = None,
                 omit: tuple[Path, ...] = ()) -> SourceScan:
    """Estimate the source size and optionally collect a whole-repo prompt within a token limit."""
    repo_tokens, prompt_tokens = 0, tokens.estimate(prompt) + 32  # chat framing allowance
    skipped = []
    blocks = []
    for path, text in source_documents(root, omit=omit):
        if text is None:
            skipped.append(path.as_posix())
            file = root / path
            if is_source(path) and not file.is_symlink() and file.is_file():
                size = file.stat().st_size
                if size > MAX_SOURCE_BYTES:
                    repo_tokens += int(size / tokens.CHARS_PER_TOKEN)
            continue
        block = f"### {path.as_posix()}\n{text}\n\n"
        repo_tokens += tokens.estimate(text)
        prompt_tokens += tokens.estimate(block)
        if limit is not None and prompt_tokens <= limit:
            blocks.append(block)
        else:
            blocks.clear()
    content = "".join([*blocks, prompt]) if limit is not None and prompt_tokens <= limit else None
    return SourceScan(repo_tokens, prompt_tokens, skipped, content)
