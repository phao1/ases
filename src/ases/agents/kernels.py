"""Discover a coding kernel once and construct its runners for a gateway."""

import argparse
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from typing import Protocol

from ases import config, platform
from ases.agents import windows
from ases.agents.dsh import DSH_PACKAGE, LocalDshRunner
from ases.agents.isolation import ISOLATIONS, WINDOWS_BWRAP_ERROR, Isolation
from ases.agents.local import WINDOWS_NPM_SHIMS, node_package_command
from ases.agents.opencode import OFFLINE_ENV, OPENCODE_PACKAGE, LocalOpenCodeRunner
from ases.agents.pi import AgentResult, LocalPiRunner, PiConfig, PiRunner, _docker_env
from ases.models import ModelProfile
from ases.privacy import SecretRedactor

_VERSION = re.compile(r"v?(\d+)\.(\d+)\.(\d+)(?:[-+][\w.+-]+)?")
_INSTALL = "Install Pi with scripts/setup_source.sh or OpenCode with scripts/setup_source.sh --with-opencode."
_WINDOWS_INSTALL = "Install Pi with scripts/setup_source.ps1 or OpenCode with scripts/setup_source.ps1 -WithOpenCode."
GIT_BASH_REQUIRED = "Git Bash is required for Pi on Windows. Install Git for Windows or set ASES_GIT_BASH."


class Kernel(Protocol):
    def run(self, workdir: Path, prompt: str, cfg: PiConfig, *, run_id: str) -> AgentResult: ...


class KernelUnavailable(ValueError):
    pass


@dataclass(frozen=True)
class Executable:
    path: Path
    version: str


@dataclass(frozen=True)
class KernelSelection:
    name: str
    version: str
    binary: Path | None = None
    node: Path | None = None
    image_id: str | None = None
    shell: Path | None = None

    @property
    def local(self) -> bool:
        return self.name != "pi-docker"

    def create(self, port: int, runs_dir: Path, *, profile: ModelProfile, redact: SecretRedactor,
               cancelled: Event | None = None, isolation: Isolation = Isolation()) -> Kernel:
        options = dict(port=port, runs_dir=runs_dir, cancelled=cancelled, profile=profile, redact=redact)
        if not self.local:
            return PiRunner(image=self.image_id, **options)
        if self.name == "pi":
            return LocalPiRunner(str(self.binary), str(self.node), shell=self.shell, isolation=isolation, **options)
        if self.name == "dsh":
            assert self.binary is not None and self.node is not None
            return LocalDshRunner(self.binary, self.node, isolation=isolation, **options)
        return LocalOpenCodeRunner(str(self.binary), node_bin=self.node, isolation=isolation, **options)


def _executable(name: str) -> Path | None:
    override = os.environ.get(f"ASES_{name.upper()}_BIN")
    if platform.WINDOWS:
        tools = config.REPO_ROOT / ".tools"
        if name == "pi":
            return windows.pi_entry(override)
        if name == "node":
            return windows.native_executable(override, tools / "node" / "node.exe", "node.exe")
        if name == "opencode":
            modules = tools / "node_modules"
            native = windows.native_executable(override, modules / "opencode-windows-x64-baseline/bin/opencode.exe",
                                               modules / "opencode-windows-x64/bin/opencode.exe", "opencode.exe")
            if native is not None:
                return native
    bundled = (Path("node/bin/node") if name == "node" else Path("node_modules/.bin") / name)
    for candidate in (override, str(config.REPO_ROOT / ".tools" / bundled), name):
        if candidate and (found := shutil.which(str(Path(candidate).expanduser()))):
            return Path(found).absolute()
    return None


def _version(binary: Path, *, node: Path | None = None, package: str | None = None) -> str | None:
    try:
        with TemporaryDirectory(prefix="ases-version-") as directory:
            home = Path(directory)
            env = Isolation().environment(home)
            command = [str(binary)]
            if node is not None:
                if platform.WINDOWS:
                    command = node_package_command(binary, node, package) if package else [str(node), str(binary)]
                    bin_dir = node.parent
                else:
                    (home / "node").symlink_to(node)
                    bin_dir = home
                env["PATH"] = str(bin_dir) + os.pathsep + env["PATH"]
            env.update(OFFLINE_ENV, PI_OFFLINE="1", PI_TELEMETRY="0")
            result = platform.run_process([*command, "--version"], cwd=home, env=env, capture_output=True,
                                          encoding="utf-8", errors="replace", timeout=6)
    except (OSError, subprocess.TimeoutExpired):
        return None
    version = result.stdout.strip()
    return version if result.returncode == 0 and _VERSION.fullmatch(version) else None


def find_node() -> Executable:
    if (path := _executable("node")) is None or (version := _version(path)) is None:
        hint = ("Install Node.js ≥ 22.19 from https://nodejs.org/en/download or set ASES_NODE_BIN."
                if platform.WINDOWS else
                "Install Node.js ≥ 22.19 with scripts/setup_source.sh --with-node or set ASES_NODE_BIN.")
        raise KernelUnavailable(hint)
    match = _VERSION.fullmatch(version)
    assert match is not None
    if tuple(map(int, match.groups())) < (22, 19, 0):
        raise KernelUnavailable(f"Node.js {version} is too old. Install Node.js ≥ 22.19 or set ASES_NODE_BIN.")
    return Executable(path, version)


def _local_pi() -> KernelSelection:
    installer = _WINDOWS_INSTALL if platform.WINDOWS else _INSTALL
    if (path := _executable("pi")) is None:
        raise KernelUnavailable("Pi executable unavailable. " + installer)
    node = find_node()
    if (version := _version(path, node=node.path)) is None:
        raise KernelUnavailable("Pi did not report a version. " + installer)
    shell = windows.git_bash() if platform.WINDOWS else None
    if platform.WINDOWS and shell is None:
        raise KernelUnavailable(GIT_BASH_REQUIRED)
    return KernelSelection("pi", version, path, node.path, shell=shell)


def _local_opencode() -> KernelSelection:
    hint = "OpenCode unavailable. " + (_WINDOWS_INSTALL if platform.WINDOWS else _INSTALL)
    if (path := _executable("opencode")) is None:
        raise KernelUnavailable(hint)
    if platform.WINDOWS and path.suffix.lower() in WINDOWS_NPM_SHIMS:
        node = find_node().path
        version = _version(path, node=node, package=OPENCODE_PACKAGE)
    else:
        node = None
        version = _version(path)
    if version is None:
        raise KernelUnavailable(hint)
    return KernelSelection("opencode", version, path, node)


def _local_dsh() -> KernelSelection:
    if (path := _executable("dsh")) is None:
        raise KernelUnavailable("Install @deepseek-ai/dsh or set ASES_DSH_BIN.")
    node = find_node()
    match = _VERSION.fullmatch(node.version)
    assert match is not None
    if tuple(map(int, match.groups())) < (24, 9, 0):
        raise KernelUnavailable("DeepSeek Harness requires Node.js 24.9 or newer.")
    if (version := _version(path, node=node.path, package=DSH_PACKAGE)) is None:
        raise KernelUnavailable("DeepSeek Harness did not report a version.")
    return KernelSelection("dsh", version, path, node.path)


def _docker_pi() -> KernelSelection:
    if platform.WINDOWS:
        raise KernelUnavailable("Pi Docker is unavailable in Windows source mode. Use --kernel pi.")
    error = "Pi image unavailable. " + _INSTALL
    if shutil.which("docker") is None:
        raise KernelUnavailable(error)
    options = dict(env=_docker_env(), capture_output=True, encoding="utf-8", errors="replace", timeout=8)
    try:
        image = subprocess.run(["docker", "image", "inspect", "-f", "{{.Id}}", config.PI_IMAGE], **options)
        image_id = image.stdout.strip()
        if image.returncode != 0 or not image_id:
            raise KernelUnavailable(error)
        result = subprocess.run(["docker", "run", "--rm", "--network", "none", "--entrypoint", "pi",
                                 image_id, "--version"], **options)
    except (OSError, subprocess.TimeoutExpired):
        raise KernelUnavailable(error) from None
    version = result.stdout.strip()
    if result.returncode != 0 or not _VERSION.fullmatch(version):
        raise KernelUnavailable("Pi image did not report a version. " + _INSTALL)
    return KernelSelection("pi-docker", version, image_id=image_id)


KERNELS = {"pi": _local_pi, "pi-docker": _docker_pi, "opencode": _local_opencode, "dsh": _local_dsh}
KERNEL_CHOICES = ("auto", *KERNELS)
AUTO_KERNELS = tuple(KERNELS)
_LEGACY_NAMES = {"local": "pi", "docker": "pi-docker"}


def kernel_choice(requested: str | None = None) -> str | None:
    choice = requested if requested is not None else os.environ.get("ASES_KERNEL") or None
    choice = _LEGACY_NAMES.get(choice, choice)
    if choice is not None and choice not in KERNEL_CHOICES:
        raise ValueError("Choose a kernel from " + ", ".join(KERNEL_CHOICES))
    return choice


def resolve_kernel(requested: str | None = None) -> KernelSelection:
    choice = kernel_choice(requested)
    if choice in KERNELS:
        return KERNELS[choice]()
    # An unspecified choice preserves the historical image preference for frozen runs.
    if choice == "auto":
        candidates = AUTO_KERNELS
    elif platform.WINDOWS:
        candidates = ("pi",)
    else:
        candidates = ("pi-docker", "pi")
    failures = []
    for name in candidates:
        if platform.WINDOWS and name == "pi-docker":
            continue
        try:
            return KERNELS[name]()
        except KernelUnavailable as exc:
            failures.append(str(exc))
    if any(error.startswith("Node.js") or error.startswith("Install Node.js") for error in failures):
        raise KernelUnavailable("No usable Pi kernel. " + next(error for error in failures if "Node.js" in error))
    raise KernelUnavailable("No usable Pi kernel. " + _INSTALL)


def add_kernel_args(parser: argparse.ArgumentParser, *, test_option: bool = True) -> None:
    parser.add_argument("--kernel", type=kernel_choice, choices=KERNEL_CHOICES, help="coding kernel (ASES_KERNEL)")

    def isolation_arg(value: str) -> str:
        if platform.WINDOWS and value == "bwrap":
            raise argparse.ArgumentTypeError(WINDOWS_BWRAP_ERROR)
        return value

    parser.add_argument("--isolation", type=isolation_arg, choices=ISOLATIONS,
                        help="local process isolation (ASES_ISOLATION)")
    if test_option:
        parser.add_argument("--sandbox-tests", action="store_true", help="use bwrap for test commands when available")
