"""Redact job artifacts and user-facing text before publication."""

import json
import re
from pathlib import Path
from typing import Any

_HOME_PATH = re.compile(r"""(?<![\w.-])(?:/(?:home|Users|root)(?=/|\b)|~/|[A-Z]:\\Users\\)[^\s<>\"'`]*""", re.I)
_ENV_PATH = re.compile(r"""[^\s<>\"'`]*\B\.env(?:\.[\w.-]+)?(?=$|[\s<>\"'`/:,)\]])""")
_CREDENTIAL = re.compile(r"\b(?:sk-[\w-]{6,}|Bearer[ \t]+[\w./+=-]+)", re.I)
_CONTAINER_PATH = re.compile(r"(?<![\w./-])/work(?=/|\b)/?")


class Redactor:
    def __init__(self, key: str | None, *, job_dir: Path | None = None, source: Path | None = None) -> None:
        paths = []
        for path, replacement in ((job_dir, ""), (source, "pristine/")):
            if path is not None and path != Path(path.anchor):
                paths.append((re.compile(re.escape(str(path)) + r"(?:/|(?=$|[^\w./-]))"), replacement))
        self.paths = paths
        self.secrets = tuple(dict.fromkeys([key, json.dumps(key)[1:-1]])) if key else ()

    def text(self, value: str) -> str:
        for secret in self.secrets:
            value = value.replace(secret, "[redacted]")
        for pattern, replacement in self.paths:
            value = pattern.sub(lambda _: replacement, value)
        value = _CONTAINER_PATH.sub("", value)
        for pattern in (_HOME_PATH, _ENV_PATH, _CREDENTIAL):
            value = pattern.sub("[redacted]", value)
        return value.encode("utf-8", errors="replace").decode()

    def json(self, value: Any) -> Any:
        if isinstance(value, str):
            return self.text(value)
        if isinstance(value, dict):
            return {self.text(name): self.json(item) for name, item in value.items()}
        if isinstance(value, (tuple, list)):
            return [self.json(item) for item in value]
        return value
