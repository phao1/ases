"""Remove endpoint details and credentials from captured output."""

import ipaddress
import json
import re
from collections.abc import Iterable
from typing import Any
from urllib.parse import urlsplit

_JSON_STRING = re.compile(rb'"(?>[^"\\\r\n]+|\\.)*"')


_MIN_HEADER_SECRET = 8


def _loopback(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class SecretRedactor:
    def __init__(self, key: str | None, *, base_url: str | None = None,
                 header_values: Iterable[str] = (), secrets: Iterable[str] = (),
                 replacement: str = "[REDACTED]") -> None:
        literals = set()
        # Short header values ("1", "search") are routing hints; replacing them would corrupt ordinary text.
        for secret in (key, *secrets, *(value for value in header_values if len(value) >= _MIN_HEADER_SECRET)):
            if secret:
                literals.update((secret, json.dumps(secret)[1:-1], json.dumps(secret, ensure_ascii=False)[1:-1]))
        patterns = []
        if base_url:
            endpoint = urlsplit(base_url)
            host = endpoint.hostname or ""
            # Match the full URL first, and also cover diagnostics that use just the authority or host.
            # A loopback address or a bare name such as "model" is not private and is common in source code.
            if not _loopback(host):
                values = [base_url.rstrip("/"), endpoint.netloc if endpoint.port else "", host if "." in host or ":" in host else ""]
                patterns.extend(r"(?i:(?<![\w.-])" + re.escape(value) + r"(?![\w-]))" for value in values if value)
        for value in sorted(literals, key=lambda text: (-len(text), text)):
            escaped = re.escape(value)
            patterns.append(r"(?<!\w)" + escaped + r"(?!\w)" if len(value) < 4 else escaped)
        self._sensitive = re.compile("|".join(patterns)) if patterns else None
        self._replacement = replacement

    def text(self, value: str) -> str:
        return self._sensitive.sub(lambda _: self._replacement, value) if self._sensitive is not None else value

    def bytes(self, value: bytes) -> bytes:
        if self._sensitive is None:
            return value
        return self.text(value.decode("utf-8", errors="surrogateescape")).encode("utf-8", errors="surrogateescape")

    def structured_bytes(self, value: bytes) -> bytes:
        """Redact JSON strings in JSON or SSE without changing framing or numeric usage."""
        if self._sensitive is None:
            return value

        def replace(match: re.Match[bytes]) -> bytes:
            literal = match[0]
            if b"\\" not in literal and self.bytes(literal) == literal:
                return literal
            try:
                text = json.loads(literal)
            except ValueError:
                return self.bytes(literal)
            safe = self.text(text)
            return json.dumps(safe).encode("ascii") if safe != text else literal

        return _JSON_STRING.sub(replace, value)

    def json(self, value: Any) -> Any:
        if isinstance(value, str):
            return self.text(value)
        if isinstance(value, dict):
            return {self.text(name): self.json(item) for name, item in value.items()}
        if isinstance(value, (tuple, list)):
            return [self.json(item) for item in value]
        return value
