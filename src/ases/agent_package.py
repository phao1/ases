"""Package the current ASES sources as the Linux program that the evaluation platform runs.

The program is a prebuilt Linux Python runtime with a zip of the sources appended, so it can be made on
any operating system without Docker or a compiler. Each build has a fresh archive ID. The program
and its digest are saved together so subsequent rounds and retries use the exact same bytes.
"""

import hashlib
import io
import json
import os
import re
import zipfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import UUID, uuid4

from ases import config
from ases.abilities import ALL, CONFIG_FILE, validate
from ases.eval_tools import prompt_window, tools_for
from ases.platform import atomic_replace

RUNTIME = config.REPO_ROOT / "runtime" / "ases-runtime-linux-x86_64"
RUNTIME_SHA256 = "49012b502620d9d83eb6f2249fa1948aa4ca27817a06315819f1943f7b817218"
_SOURCES = Path(__file__).resolve().parent
_ZIP_DATE = (1980, 1, 1, 0, 0, 0)


_LABEL_PREFIX = "ases-"


def is_package_label(label: str) -> bool:
    return re.fullmatch(_LABEL_PREFIX + r"[0-9a-f]{12}", label) is not None


def package_label(digest: str) -> str:
    return f"{_LABEL_PREFIX}{digest[:12]}"


@dataclass(frozen=True)
class AgentPackage:
    path: Path
    sha256: str

    @property
    def label(self) -> str:
        """The platform version name. It identifies the exact program."""
        return package_label(self.sha256)


@dataclass(frozen=True)
class AgentSettings:
    abilities: tuple[str, ...] = ALL
    window: int | None = None
    opencode: str | None = None
    time_limit_s: int | None = None
    knockout: str | None = None

    @classmethod
    def validated(cls, selected: Sequence[str] | None, window: int | None, opencode: str | None,
                  time_limit_s: int | None = None, knockout: str | None = None) -> "AgentSettings":
        if time_limit_s is not None and (type(time_limit_s) is not int or not 1 <= time_limit_s <= 3600
                                         or opencode != "scout"):
            raise ValueError("联调时限仅适用于 ASES 探查模式，须为 1 到 3600 秒的整数。")
        if opencode not in (None, "native", "scout"):
            raise ValueError("OpenCode 模式必须是 native 或 scout。")
        if opencode == "native":
            if selected:
                raise ValueError("原生 OpenCode 对照组不能启用 ASES 能力。")
            selected = ()
        enabled = validate(selected, knockout=knockout)
        if window is not None:
            if type(window) is not int or window <= 0:
                raise ValueError("上下文窗口必须是正整数。")
            if opencode != "native" and prompt_window(window, tools_for(enabled)) <= 0:
                raise ValueError("上下文窗口不足以容纳 ASES 工具定义与输出预算。")
        return cls(enabled, window, opencode, time_limit_s, knockout)


def _archive(sources: Path, settings: AgentSettings, build_id: UUID) -> bytes:
    files = sorted((path.relative_to(sources.parent).as_posix(), path) for path in sources.rglob("*.py")
                   if "__pycache__" not in path.parts)
    buffer = io.BytesIO()
    # Stored, not deflated: compressed bytes depend on the zlib build, which would change the checksum.
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_STORED) as archive:
        # The comment is part of the bytes hashed by both sides, but changes
        # neither the Python modules nor the agent's packaged settings.
        archive.comment = b"ases-build:" + build_id.hex.encode("ascii")

        def write(name: str, data: bytes) -> None:
            entry = zipfile.ZipInfo(name, _ZIP_DATE)
            entry.create_system, entry.external_attr = 3, 0o644 << 16
            archive.writestr(entry, data)

        for name, path in files:
            write(name, path.read_bytes().replace(b"\r\n", b"\n"))
        if settings != AgentSettings():
            options: dict[str, object] = {"abilities": settings.abilities}
            if settings.knockout is not None:
                options["knockout"] = settings.knockout
            if settings.window is not None:
                options["window"] = settings.window
            if settings.time_limit_s is not None:
                options["time_limit_s"] = settings.time_limit_s
            if settings.opencode is not None:
                from ases.eval_bundle import bundle_opencode

                options["opencode"] = settings.opencode
                bundle_opencode(archive)
            write(f"ases/{CONFIG_FILE}", json.dumps(options, separators=(",", ":")).encode())
    return buffer.getvalue()


def build(directory: Path, *, runtime: Path = RUNTIME, runtime_sha256: str = RUNTIME_SHA256,
          sources: Path = _SOURCES, abilities: Sequence[str] | None = None,
          window: int | None = None, opencode: str | None = None, time_limit_s: int | None = None,
          build_id: UUID | None = None, knockout: str | None = None) -> AgentPackage:
    """Build a fresh package, or reproduce one by explicitly pinning its build ID."""
    settings = AgentSettings.validated(abilities, window, opencode, time_limit_s, knockout)
    try:
        program = runtime.read_bytes()
    except OSError:
        raise ValueError(f"找不到 ASES 的 Linux 运行环境 {runtime}。请从 ASES 代码仓库目录启动，并更新到最新代码。") from None
    if hashlib.sha256(program).hexdigest() != runtime_sha256:
        raise ValueError(f"ASES 的 Linux 运行环境 {runtime} 内容不完整。请重新下载代码。")
    program += _archive(sources, settings, build_id if build_id is not None else uuid4())
    return _save(directory, program)


def reissue(original: AgentPackage, build_id: UUID) -> AgentPackage:
    """Change only the fixed-width archive comment, even after a source checkout changes."""
    program = original.path.read_bytes()
    if hashlib.sha256(program).hexdigest() != original.sha256:
        raise ValueError("原程序校验失败，已停止补包。")
    if not re.fullmatch(rb"ases-build:[0-9a-f]{32}", program[-43:]):
        raise ValueError("原程序缺少构建编号，已停止补包。")
    return _save(original.path.parent, program[:-32] + build_id.hex.encode("ascii"))


def _save(directory: Path, program: bytes) -> AgentPackage:
    digest = hashlib.sha256(program).hexdigest()
    directory.mkdir(parents=True, exist_ok=True)
    package = AgentPackage(directory / f"ases-agent-{digest[:12]}", digest)
    if package.path.is_file() and hashlib.sha256(package.path.read_bytes()).hexdigest() == digest:
        return package
    with NamedTemporaryFile(dir=directory, prefix=".ases-agent-", delete=False) as stream:
        staged = Path(stream.name)
        stream.write(program)
    try:
        os.chmod(staged, 0o755)
        atomic_replace(staged, package.path)
    finally:
        staged.unlink(missing_ok=True)
    return package
