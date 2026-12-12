"""Ship the same lockfile-pinned Linux OpenCode with each experiment program."""

import hashlib
import io
import pkgutil
import shutil
import tarfile
from pathlib import Path
from zipfile import ZipFile, ZipInfo

from ases import config

VERSION = "1.19.6"
ARCHIVE = f"opencode-linux-x64-baseline-{VERSION}.tgz"
_INTEGRITY = "514i1cj8ZGcgQKXg3EqAe2YVV5ID7EK3u6LuIqsSPhpVnWDwWjiJejYzhOWHbRMYpfbVbt6DHabs9BUbwHn7zg=="
_BINARY_SHA256 = "aab0a58cd7fc5a1f17495b76c08e79989d331653d8b63156aca2f6e9e36d1173"


def bundle_opencode(archive: ZipFile) -> None:
    from base64 import b64decode

    runtime = config.REPO_ROOT / "runtime"
    path = runtime / ARCHIVE
    if not path.is_file():
        raise ValueError(f"请从仓库同步 runtime/{ARCHIVE} 后再启动实验。")
    with path.open("rb") as source:
        if hashlib.file_digest(source, "sha512").digest() != b64decode(_INTEGRITY):
            raise ValueError("OpenCode 与仓库锁定的版本校验值不一致，请重新同步。")
        source.seek(0)
        info = ZipInfo(f"ases/{ARCHIVE}")
        info.create_system = 3
        with archive.open(info, "w") as output:
            shutil.copyfileobj(source, output)
    license_info = ZipInfo("ases/OpenCode-LICENSE.txt")
    license_info.create_system = 3
    archive.writestr(license_info, (runtime / "OpenCode-LICENSE.txt").read_bytes().replace(b"\r\n", b"\n"))


def extract_opencode(state_dir: Path) -> Path:
    """Extract only the executable into the attempt's private, disposable directory."""
    path = state_dir / "opencode"
    data = pkgutil.get_data(__package__, ARCHIVE)
    if not data:
        raise ValueError("Missing packaged OpenCode runtime")
    with tarfile.open(fileobj=io.BytesIO(data), mode="r|gz") as package:
        for entry in package:
            if entry.name == "package/bin/opencode" and entry.isfile():
                with package.extractfile(entry) as source, path.open("xb") as output:
                    shutil.copyfileobj(source, output)
                break
    with path.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != _BINARY_SHA256:
            raise ValueError("OpenCode executable failed integrity verification")
    path.chmod(0o700)
    return path
