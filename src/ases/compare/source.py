"""Access a local tree or a shallow Git checkout, then stage a comparable snapshot."""

import os
import re
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit
from urllib.request import url2pathname

from ases import config, platform
from ases.models import LOCAL_MODELS
from ases.paths import windows_filename
from ases.repository import SourceScan, copy_snapshot, excluded, scan_sources, tree_sha256


def git_env() -> dict[str, str]:
    env = {"PATH": platform.host_path(), "GIT_TERMINAL_PROMPT": "0",
           "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}
    if sock := os.environ.get("SSH_AUTH_SOCK"):
        env["SSH_AUTH_SOCK"] = sock
    return env


@cache
def _primary_root(root: Path) -> Path:
    try:
        result = platform.run_git("rev-parse", "--path-format=absolute", "--git-common-dir", cwd=root,
                                  env=git_env(), check=True, capture_output=True, encoding="utf-8", timeout=5)
        return Path(result.stdout.strip()).resolve().parent
    except (OSError, subprocess.SubprocessError):
        return root


def _protected_dirs() -> tuple[Path, ...]:
    root = config.REPO_ROOT
    return tuple(path.resolve() for path in (root / "runs", config.RUNS_DIR, _primary_root(root) / "runs"))


def _local_path(value: str) -> Path:
    if any(excluded(part) for part in Path(value).parts):
        raise ValueError("The repository path contains an excluded directory")
    try:
        path = Path(value).expanduser().resolve(strict=True)
    except (OSError, RuntimeError):
        raise ValueError("The repository must be a readable directory") from None
    if any(excluded(part) for part in path.parts) or any(path.is_relative_to(folder) for folder in _protected_dirs()):
        raise ValueError("The repository cannot be inside ASES runs or an excluded directory")
    if not path.is_dir() or not os.access(path, os.R_OK | os.X_OK):
        raise ValueError("The repository must be a readable directory")
    return path


@dataclass(frozen=True)
class RepoSource:
    local: Path | None
    url: str | None
    ref: str

    @classmethod
    def parse(cls, repo: str, ref: str = "") -> "RepoSource":
        if repo.startswith("file://"):
            url = urlsplit(repo)
            if url.netloc not in {"", "localhost"} or url.query or url.fragment or not url.path.startswith("/"):
                raise ValueError("A file Git URL must name a local bare repository or checkout")
            path = _local_path(url2pathname(url.path))
            return cls(path, path.as_uri(), ref)
        if "://" in repo:
            url = urlsplit(repo)
            if (url.scheme not in {"https", "http", "ssh", "git"} or not url.hostname or not url.path
                    or url.password is not None or (url.username is not None and url.scheme != "ssh")
                    or url.query or url.fragment):
                raise ValueError("Use a Git URL without credentials or a local directory")
            return cls(None, repo, ref)
        if re.fullmatch(r"[\w.-]+@[\w.-]+:[^\s]+", repo) and not Path(repo).exists():
            return cls(None, repo, ref)
        path = _local_path(repo)
        return cls(path, path.as_uri() if ref else None, ref)

    @property
    def label(self) -> str:
        return self.local.name if self.local is not None else self.url or "repository"

    @property
    def package_name(self) -> str:
        """Directory name for working copies. The code graph uses the root directory's name as the
        package name when the root has `__init__.py`, so working copies keep the source's own name."""
        raw = self.local.name if self.local is not None else urlsplit(self.url or "").path.rstrip("/")
        name = re.sub(r"\.git$", "", raw.rsplit("/", 1)[-1])
        name = re.sub(r"\W", "_", name)
        return name if name.isidentifier() and (not platform.WINDOWS or windows_filename(name)) else "repo"

    @contextmanager
    def _checkout(self, temp_parent: Path | None = None) -> Iterator[Path]:
        if self.url is None:
            assert self.local is not None
            yield self.local
        else:
            with TemporaryDirectory(prefix="ases-clone-", dir=temp_parent) as temp:
                clone = Path(temp) / "repo"
                _git("clone", "--depth", "1", "--no-tags", "--no-checkout", "--", self.url, str(clone))
                revision = "HEAD"
                if self.ref:
                    _git("-C", str(clone), "fetch", "--depth", "1", "--", "origin", self.ref)
                    revision = "FETCH_HEAD"
                # Keep excluded paths out of the checkout itself, including tracked environment files.
                _git("-C", str(clone), "sparse-checkout", "set", "--no-cone", "--stdin",
                     stdin=("/*\n!**/.[Ee][Nn][Vv]\n!**/.[Ee][Nn][Vv].*\n!**/node_modules\n!**/.venv\n"
                            f"!**/__pycache__\n!**/.pytest_cache\n!**/{LOCAL_MODELS}\n"))
                _git("-C", str(clone), "checkout", "--detach", revision)
                yield clone

    def scan(self, prompt: str, *, omit: tuple[Path, ...] = ()) -> SourceScan:
        with self._checkout() as source:
            return scan_sources(source, prompt, omit=(*_protected_dirs(), *omit))

    def stage(self, dest: Path, *, omit: tuple[Path, ...] = ()) -> str:
        with self._checkout(dest.parent) as source:
            copy_snapshot(source, dest, omit=(*_protected_dirs(), *omit))
        return tree_sha256(dest)


def _git(*args: str, stdin: str | None = None) -> None:
    try:
        result = platform.run_git("-c", f"core.hooksPath={os.devnull}", *args, env=git_env(),
                                  input=stdin, capture_output=True, encoding="utf-8", errors="replace", timeout=120)
    except FileNotFoundError:
        raise ValueError("Git is required to clone the repository") from None
    except subprocess.TimeoutExpired:
        raise ValueError("Git timed out preparing the repository") from None
    if result.returncode:
        tail = result.stderr.strip().splitlines()[-1:] or ["invalid repository or ref"]
        raise ValueError(f"Git could not prepare the repository ({tail[0][:300]})")
