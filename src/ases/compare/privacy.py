"""Redact job artifacts and user-facing text before publication."""

import re
from collections.abc import Iterable
from pathlib import Path

from ases import platform
from ases.privacy import SecretRedactor

_HOME_PATH = re.compile(r"""(?<![\w.-])(?:/(?:home|Users|root)(?=/|\b)|~/|[A-Z]:[\\/]Users[\\/])[^\s<>\"'`]*""", re.I)
_ENV_PATH = re.compile(r"""[^\s<>\"'`]*\B\.env(?:\.[\w.-]+)?(?=$|[\s<>\"'`\\/:,)\]])""", re.I)
_CREDENTIAL = re.compile(r"\b(?:sk-[\w-]{6,}|Bearer[ \t]+[\w./+=-]+)", re.I)
_CONTAINER_PATH = re.compile(r"(?<![\w./-])/work(?=/|\b)/?")


class Redactor(SecretRedactor):
    def __init__(self, key: str | None, *, job_dir: Path | None = None, source: Path | None = None,
                 base_url: str | None = None, header_values: Iterable[str] = ()) -> None:
        super().__init__(key, base_url=base_url, header_values=header_values, replacement="[redacted]")
        paths = []
        for path, replacement in ((job_dir, ""), (source, "pristine/")):
            if path is not None and path != Path(path.anchor):
                if platform.WINDOWS:
                    prefix = r"[\\/]".join(map(re.escape, path.as_posix().split("/")))
                    pattern = re.compile(prefix + r"(?:[\\/]|(?=$|[^\w.\\/-]))", re.I)
                else:
                    pattern = re.compile(re.escape(str(path)) + r"(?:/|(?=$|[^\w./-]))")
                paths.append((pattern, replacement))
        self.paths = paths

    def text(self, value: str) -> str:
        value = super().text(value)
        for pattern, replacement in self.paths:
            value = pattern.sub(lambda _: replacement, value)
        value = _CONTAINER_PATH.sub("", value)
        for pattern in (_HOME_PATH, _ENV_PATH, _CREDENTIAL):
            value = pattern.sub("[redacted]", value)
        return value.encode("utf-8", errors="replace").decode()
