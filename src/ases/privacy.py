"""Remove endpoint details and credentials from captured output."""

import ipaddress
import json
import re
from collections.abc import Iterable
from typing import Any
from urllib.parse import urlsplit

_JSON_STRING = re.compile(rb'"(?>[^"\\\r\n]+|\\.)*"')


_MIN_HEADER_SECRET = 8
# Match credentials in text, JSON strings (including nested escaped requests), and header pairs. Bare names such as
# token or password are left alone: they are ordinary variables in the code and patches people read here.
_CREDENTIAL_FIELD = re.compile(
    r'''(?P<field>(?<![\w-])(?:(?:[a-z0-9]+[-_])*(?:api[-_]?key|auth[-_]?token)|'''
    r'''(?:proxy[-_])?authorization|(?:set[-_])?cookie|(?:access|refresh|bearer)[-_]?token)(?P<key_quote>\\?["'])?[ \t]*(?:[:=]|(?(key_quote),|(?!)))[ \t]*)'''
    r'''(?:(?P<escaped>\\["'])(?:(?!(?P=escaped))[^\r\n])*+(?P<escaped_end>(?P=escaped))?'''
    r'''|(?P<quote>["'])(?:(?!(?P=quote))[^\\\r\n]|\\[^\r\n])*+(?P<quote_end>(?P=quote))?'''
    r'''|(?:Bearer[ \t]+|Basic[ \t]+)?[^\s"',;{}\[\]<>]+)''', re.IGNORECASE | re.ASCII,
)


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
                 replacement: str = "[REDACTED]", credential_fields: bool = False) -> None:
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
        self._literals = tuple(sorted(literals, key=lambda text: (-len(text), text)))
        for value in self._literals:
            escaped = re.escape(value)
            patterns.append(r"(?<!\w)" + escaped + r"(?!\w)" if len(value) < 4 else escaped)
        self._sensitive = re.compile("|".join(patterns)) if patterns else None
        self._replacement = replacement
        self._credential_fields = credential_fields

    def text(self, value: str) -> str:
        if self._sensitive is not None:
            value = self._sensitive.sub(lambda _: self._replacement, value)
        return _CREDENTIAL_FIELD.sub(self._field, value) if self._credential_fields else value

    def _field(self, match: re.Match[str]) -> str:
        opening = match["escaped"] or match["quote"] or ""
        closing = match["escaped_end"] or match["quote_end"] or ""
        if not opening and (key_quote := match["key_quote"]):
            opening = closing = key_quote
        return match["field"] + opening + self._replacement + closing

    def bytes(self, value: bytes, *, truncated: bool = False) -> bytes:
        if self._sensitive is None and not self._credential_fields:
            return value
        text = value.decode("utf-8", errors="surrogateescape")
        if truncated:
            # The read limit may land in the middle of a known credential.
            hidden = 0
            for secret in self._literals:
                for width in range(min(len(text), len(secret) - 1), hidden, -1):
                    if secret.startswith(text[-width:]):
                        hidden = width
                        break
            if hidden:
                text = text[:-hidden] + self._replacement
        return self.text(text).encode("utf-8", errors="surrogateescape")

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
