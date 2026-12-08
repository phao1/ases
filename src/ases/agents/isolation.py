"""Workspace placement and launch environment for source runs."""

import hashlib
import os
import shutil
import subprocess
import sys
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory, gettempdir
from typing import Any

from ases import config, platform

ISOLATIONS = ("auto", "bwrap", "none")
WINDOWS_BWRAP_ERROR = "bwrap isolation is unavailable on native Windows. Use --isolation none or auto."
WORK = Path("/work")
HOME = Path("/agent")
_SYSTEM_PATH = "/usr/local/bin:/usr/bin:/bin:/usr/local/sbin:/usr/sbin:/sbin"
_WARNING = "! bwrap 不可用，本次使用 isolation=none，命令以当前用户权限运行。"


@dataclass(frozen=True)
class Mount:
    source: Path
    target: Path


def _system_dirs() -> tuple[Path, ...]:
    return tuple(path for path in (Path("/usr"), Path("/bin"), Path("/sbin"), Path("/etc"),
                                   *sorted(Path("/").glob("lib*"))) if path.is_dir())


def _overlaps(a: Path, b: Path) -> bool:
    return a.is_relative_to(b) or b.is_relative_to(a)


@dataclass(frozen=True)
class Isolation:
    bwrap: str | None = None
    read_only: tuple[Path, ...] = ()

    @property
    def mode(self) -> str:
        return "bwrap" if self.bwrap else "none"

    def _base(self) -> list[str]:
        assert self.bwrap is not None
        command = [self.bwrap, "--die-with-parent", "--unshare-pid", "--new-session",
                   "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp"]
        for path in (*_system_dirs(), *self.read_only):
            command.extend(("--ro-bind", str(path), str(path)))
        return command

    def command(self, argv: list[str], workdir: Path, home: Path, *,
                mounts: Sequence[Mount] = (), private: Sequence[Path] = ()) -> list[str]:
        if self.bwrap is None:
            return argv
        if any(_overlaps(path, folder.resolve()) for path in self.read_only for folder in (workdir, home, *private)):
            raise ValueError("ASES_SANDBOX_RO must be separate from the run workdir and private files")
        command = self._base()
        system = tuple(path.resolve() for path in _system_dirs())
        hidden: list[Path] = []
        # An installation or workspace can be placed under /usr on some machines.
        protected = {entry.resolve() for entry in (Path.home(), config.REPO_ROOT, config.RUNS_DIR, work_base(), *private)}
        for path in sorted(protected, key=lambda entry: (len(entry.parts), str(entry))):
            if (path.is_dir() and any(path != root and path.is_relative_to(root) for root in system)
                    and not any(path.is_relative_to(parent) for parent in hidden)):
                command.extend(("--tmpfs", str(path)))
                hidden.append(path)
        for mount in mounts:
            command.extend(("--ro-bind", str(mount.source), str(mount.target)))
        for path in hidden:
            command.extend(("--remount-ro", str(path)))
        return [*command, "--bind", str(workdir.resolve()), str(WORK), "--bind", str(home.resolve()), str(HOME),
                "--chdir", str(WORK), "--", *argv]

    def environment(self, home: Path, *, bin_dirs: Sequence[Path] = ()) -> dict[str, str]:
        visible = HOME if self.bwrap else home
        path = _SYSTEM_PATH if self.bwrap else platform.host_path()
        tool_dirs = [*bin_dirs, *(directory / "bin" for directory in self.read_only)]
        env = {"PATH": os.pathsep.join([*map(str, tool_dirs), path]), "HOME": str(visible),
               "SHELL": "/bin/sh", "LANG": "C.UTF-8", "TERM": "dumb",
               "TMPDIR": "/tmp" if self.bwrap else str(home / "tmp")}
        for field in ("cache", "config", "data", "state", "runtime"):
            directory = home / field
            directory.mkdir(mode=0o700, exist_ok=True)
            name = "XDG_RUNTIME_DIR" if field == "runtime" else f"XDG_{field.upper()}_HOME"
            env[name] = str(visible / field)
        if not self.bwrap:
            (home / "tmp").mkdir(mode=0o700, exist_ok=True)
        if platform.WINDOWS:
            env.update(platform.windows_environment(home))
            env["SHELL"] = env["COMSPEC"]
        for name in ("JAVA_HOME", "MAVEN_HOME", "M2_HOME"):
            if value := os.environ.get(name):
                if not self.bwrap:
                    env[name] = value
                else:
                    resolved = Path(value).expanduser().resolve()
                    if any(resolved.is_relative_to(path.resolve()) for path in (*_system_dirs(), *self.read_only)):
                        env[name] = str(resolved)
        return env


def isolation_choice(requested: str | None = None) -> str:
    choice = requested if requested is not None else os.environ.get("ASES_ISOLATION", "auto")
    if choice not in ISOLATIONS:
        raise ValueError("Choose isolation auto, bwrap or none")
    return choice


def resolve_isolation(requested: str | None = None, *, warn: bool = True) -> Isolation:
    choice = isolation_choice(requested)
    if choice == "none":
        return Isolation()
    binary = shutil.which("bwrap") if not platform.WINDOWS and sys.platform == "linux" else None
    if binary is not None:
        paths = tuple(dict.fromkeys(Path(value).expanduser().resolve()
                                    for value in os.environ.get("ASES_SANDBOX_RO", "").split(os.pathsep) if value))
        protected = (config.REPO_ROOT.resolve(), config.RUNS_DIR.resolve(), work_base(),
                     WORK, HOME, Path("/proc"), Path("/dev"), Path("/opt/ases-kernel"), Path("/opt/ases-node"))
        if any(not path.is_dir() or Path.home().resolve().is_relative_to(path)
               or any(_overlaps(path, root) for root in protected)
               or path == Path("/tmp") for path in paths):
            raise ValueError("ASES_SANDBOX_RO must list individual JDK or Maven installation directories")
        isolation = Isolation(str(Path(binary).absolute()), paths)
        try:
            probe = subprocess.run([*isolation._base(), "--", "/usr/bin/true"], env={"PATH": _SYSTEM_PATH},
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
            if probe.returncode == 0:
                return isolation
        except (OSError, subprocess.TimeoutExpired):
            pass
    if choice == "bwrap":
        if platform.WINDOWS:
            raise ValueError(WINDOWS_BWRAP_ERROR)
        raise ValueError("bwrap isolation is unavailable. Install bubblewrap and enable unprivileged user namespaces.")
    if warn:
        print(_WARNING, file=sys.stderr)
    return Isolation()


def work_base() -> Path:
    default = Path(gettempdir()) / "ases" if platform.WINDOWS else Path.home() / ".cache" / "ases" / "work"
    return Path(os.environ.get("ASES_WORK_DIR", default)).expanduser().resolve()


def work_root(experiment: Path) -> Path:
    identity = os.path.normcase(str(experiment.resolve())) if platform.WINDOWS else experiment.resolve()
    digest = hashlib.sha256(os.fsencode(identity)).hexdigest()[:12 if platform.WINDOWS else 20]
    root = (work_base() / digest).resolve()
    if any(root.is_relative_to(path.resolve()) for path in (config.REPO_ROOT, experiment)):
        raise ValueError("ASES_WORK_DIR must put local workdirs outside the ASES repo and experiment directory")
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    return root


def python_mounts(*, include_venv: bool = False) -> tuple[Mount, ...]:
    """Expose Python installations needed by a test or REPL, including console-script shebangs."""
    system = _system_dirs()
    prefixes = (sys.base_prefix, sys.prefix) if include_venv else (sys.base_prefix,)
    return tuple(Mount(path.resolve(), path) for path in dict.fromkeys(map(Path, prefixes))
                 if not any(path.is_relative_to(directory) for directory in system))


@contextmanager
def test_launch(command: list[str] | str, workdir: Path, env: dict[str, str],
                isolation: Isolation | None) -> Iterator[tuple[list[str] | str, dict[str, str]]]:
    if platform.WINDOWS:
        with TemporaryDirectory(prefix="at-") as directory:
            home = Path(env.get("HOME", directory))
            path = os.pathsep.join((str(Path(sys.executable).parent), platform.host_path()))
            yield command, {**env, **platform.windows_environment(home), "PATH": path}
        return
    if isolation is None or isolation.bwrap is None:
        yield command, env
        return
    with TemporaryDirectory(prefix="ases-test-home-") as directory:
        home = Path(directory)
        child_env = isolation.environment(home, bin_dirs=(Path(sys.executable).parent,))
        child_env.update({key: value for key, value in env.items() if key not in ("HOME", "PATH", "PYTHONPYCACHEPREFIX")})
        if "PYTHONPYCACHEPREFIX" in env:
            child_env["PYTHONPYCACHEPREFIX"] = "/tmp/pycache"
        argv = ["/bin/sh", "-c", command] if isinstance(command, str) else command
        yield isolation.command(argv, workdir, home, mounts=python_mounts(include_venv=True)), child_env


def run_test_process(command: list[str], cwd: Path, *, env: dict[str, str] | None = None,
                     isolation: Isolation | None = None, **options: Any) -> subprocess.CompletedProcess:
    with test_launch(command, cwd, env or {}, isolation) as (argv, child_env):
        assert isinstance(argv, list)
        return platform.run_process(argv, cwd=cwd, env=child_env, **options)
