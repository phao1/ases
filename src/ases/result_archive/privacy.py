"""Redact credentials and machine identifiers from decoded result data."""

import ipaddress
import os
import re
from collections import Counter
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

_SECRET = re.compile(
    r"""\b(?:sk-[A-Za-z0-9_-]+|(?:gh[pousr]_|hf_|glpat-)[\w-]{6,}|AKIA[A-Z0-9]{16}|"""
    r"""Bearer[ \t]+[^\s<>"'\x60,;]+|"""
    r"""(?:[\w-]*[_-])?api[_-]?key["']?\s*[:=]\s*(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[^\s<>"'\x60,;]+)|"""
    r"""eyJ[\w-]+\.[\w-]+\.[\w-]+)""", re.I,
)
_KEY_ENV = re.compile(r"(?:\w+_)?(?:API_KEY|API_TOKEN|ACCESS_TOKEN|AUTH_TOKEN)|ASES_\w+_KEY|SCA_MODEL_KEY", re.I)
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_HOME_BASE = r"(?:/(?:home|Users|var/home|root)|[a-z]:[/\\]Users)(?=[/\\]|\b)"
# A scheme-relative URL needs a dotted host, so that the operator in `price//PERCENT` stays code.
_URL = re.compile(r"""(?<![\w./-])(?:[a-z][a-z0-9+.-]*://|//(?=(?:[\w-]+\.)+[a-z]))[^\s<>"'\x60\\]+""", re.I)
_EMAIL = re.compile(r"[\w.!#$%&'*+/=?^_{}|~-]+@(?:[\w-]+\.)+[\w-]+")
_IPV4 = re.compile(r"(?<![\w.])(?:[0-9]{1,3}\.){3}[0-9]{1,3}(?::[0-9]+)?(?![\w]|\.\d)")
_IPV6 = re.compile(
    r"(?<![\w:])(?:\[[a-f0-9:.]+(?:%[\w.-]+)?\](?::[0-9]+)?|"
    r"(?:[a-f0-9]{0,4}:){2,}[a-f0-9:.]*(?:%[\w.-]+)?)(?![\w:])", re.I,
)
_DNS = re.compile(
    r"(?<![\w./@+-])(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z][a-z0-9-]*"
    r"(?::[0-9]+)?(?![\w-]|\.\w)", re.I,
)
_HOST_SETTING = re.compile(
    r"\b((?:[\w-]+[_-])?(?:host|hostname|server|endpoint)\s*[:=]\s*)([\w.-]+)(?::[0-9]+)?", re.I,
)
_LONG_TOKEN = re.compile(
    r"(?<![\w+-])[a-z0-9_+-]{24,}={0,2}(?![\w+-])"
    r"|(?<![\w+/])[a-z0-9+/]{24,}={1,2}(?![\w+/])", re.I,
)
_PUBLIC_HOSTS = frozenset({
    "localhost", "127.0.0.1", "github.com", "api.github.com", "www.github.com", "raw.githubusercontent.com",
    "huggingface.co", "www.huggingface.co", "repo.maven.apache.org", "repo1.maven.org", "repo2.maven.org",
    "search.maven.org", "central.sonatype.com", "api.deepseek.com",
})
_FILE_SUFFIXES = frozenset({
    "py", "pyi", "js", "ts", "jsx", "tsx", "go", "rs", "java", "c", "cc", "cpp", "h", "rb", "sh",
    "md", "rst", "txt", "json", "jsonl", "yaml", "yml", "toml", "ini", "log", "tgz", "zip", "css", "html",
})
_DOMAIN_SUFFIXES = frozenset({
    "app", "arpa", "biz", "cloud", "cluster", "com", "company", "corp", "dev", "edu", "example",
    "gov", "home", "info", "int", "internal", "intra", "intranet", "invalid", "lan", "local",
    "localdomain", "localhost", "mil", "net", "network", "org", "office", "online", "priv",
    "private", "services", "site", "svc", "tech", "test",
})
_ID_FIELDS = frozenset({
    "id", "run_id", "call_run_id", "task_id", "session_id", "job_id", "git_commit", "code_commit",
    "tasks_sha256", "task_sha256", "tree_sha256", "sha256", "pi_log_dir",
})
_RUN_ID = re.compile(r"[A-Z][A-Za-z0-9]*-[A-Za-z0-9_.-]+-r[0-9]+(?:\.[A-Za-z0-9_-]+)*")
_SCHEMA_KEY = re.compile(r"[a-z][a-z0-9]*(?:_[a-z0-9]+)+")
_KEY_REFERENCE = {"api_key_env", "api-key-env", "key_env"}


def configured_keys(data: Any) -> Iterator[str]:
    if isinstance(data, dict):
        for key, value in data.items():
            if key in _KEY_REFERENCE and isinstance(value, str) and _ENV_NAME.fullmatch(value):
                yield value
            yield from configured_keys(value)
    elif isinstance(data, list):
        for value in data:
            yield from configured_keys(value)


def _public(host: str) -> bool:
    return host.lower().rstrip(".") in _PUBLIC_HOSTS


def _secret_field(name: str) -> bool:
    compact = re.sub(r"[_ -]", "", name.lower())
    return compact.endswith(("apikey", "apitoken", "accesstoken", "authtoken")) or compact in {
        "accesskey", "authorization", "clientsecret", "password", "secret", "token",
    }


def _random_looking(token: str) -> bool:
    """Tell an opaque credential from a long code identifier such as `format_daily_audit_record_line`."""
    if re.fullmatch(r"[a-f0-9]{32,}", token, re.I):
        return True
    # Names switch between letters and digits a few times at most. Base62 and base64 text does so constantly.
    switches = re.findall(r"(?<=[A-Za-z])(?=[0-9])|(?<=[0-9])(?=[A-Za-z])", token)
    return len(switches) >= max(4, len(token) // 8)


class Redactions:
    def __init__(self, key_names: Iterable[str] = ()) -> None:
        names = set(key_names) | {name for name in os.environ if _KEY_ENV.fullmatch(name)}
        secrets = {value for name in names if (value := os.environ.get(name))}
        literals = [re.escape(secret) for secret in sorted(secrets, key=lambda value: (-len(value), value))]
        self.literal = re.compile("|".join(literals)) if literals else None
        home = Path.home()
        prefix = _HOME_BASE
        if home.is_absolute() and home != Path(home.anchor):
            prefix = rf"(?:{prefix}|{re.escape(str(home))}(?=[/\\]|\b))"
        self.home = re.compile(rf"""(?<![\w./-])(?:file://)?{prefix}[^\s<>"'\x60|,;)\]]*""", re.I)
        self.counts: Counter[str] = Counter()

    def _replace(self, kind: str, replacement: str) -> str:
        self.counts[kind] += 1
        return replacement

    def _url(self, match: re.Match[str]) -> str:
        value = match[0]
        if value.startswith("///"):
            return value
        try:
            url = urlsplit(value.rstrip(".,;)"))
            if url.hostname and _public(url.hostname):
                if url.username is not None:
                    return self._replace("credentials", value.replace(url.netloc, url.netloc.rsplit("@", 1)[1], 1))
                return value
        except ValueError:
            pass
        return self._replace("hosts", "<host>")

    def _ip(self, match: re.Match[str], version: int) -> str:
        value = match[0]
        address = (value.split(":", 1)[0] if version == 4 else
                   value[1:].split("]", 1)[0] if value.startswith("[") else value.rstrip("."))
        try:
            ipaddress.ip_address(address)
        except ValueError:
            return value
        if _public(address):
            return value
        return self._replace("hosts", "<host>") + ("." if value.endswith(".") else "")

    def _hostname(self, match: re.Match[str]) -> str:
        host, sep, _port = match[0].partition(":")
        suffix = host.rsplit(".", 1)[-1].lower()
        # Bare dotted code symbols can resemble DNS names. Ports and URL syntax
        # disambiguate hosts outside the usual public and private DNS suffixes.
        has_dns_suffix = suffix in _DOMAIN_SUFFIXES or (len(suffix) == 2 and suffix not in _FILE_SUFFIXES)
        file_line = suffix in _FILE_SUFFIXES and _port.isdigit()  # `reports.py:13`
        if _public(host) or file_line or (not sep and not has_dns_suffix):
            return match[0]
        return self._replace("hosts", "<host>")

    def text(self, text: str, *, identifier: bool = False, host_field: bool = False) -> str:
        text = self.home.sub(lambda _: self._replace("home paths", "~"), text)
        text = _URL.sub(self._url, text)
        text = _EMAIL.sub(lambda _: self._replace("email addresses", "<email>"), text)
        text = _IPV6.sub(lambda match: self._ip(match, 6), text)
        text = _IPV4.sub(lambda match: self._ip(match, 4), text)
        text = _HOST_SETTING.sub(
            lambda match: match[0] if _public(match[2]) else match[1] + self._replace("hosts", "<host>"), text,
        )
        if host_field and re.fullmatch(r"[\w.-]+(?::[0-9]+)?", text) and not _public(text.partition(":")[0]):
            text = self._replace("hosts", "<host>")
        if not (identifier and _RUN_ID.fullmatch(text)):
            text = _DNS.sub(self._hostname, text)
        if self.literal:
            text = self.literal.sub(lambda _: self._replace("credentials", "[redacted]"), text)
        text = _SECRET.sub(lambda _: self._replace("credentials", "[redacted]"), text)
        if not identifier:
            text = _LONG_TOKEN.sub(lambda match: self._replace("long tokens", "[redacted]")
                                   if _random_looking(match[0]) else match[0], text)
        return text

    def json(self, value: Any, field: str = "") -> Any:
        if isinstance(value, str):
            host = field.replace("-", "_").lower().rsplit("_", 1)[-1]
            return self.text(value, identifier=field in _ID_FIELDS, host_field=host in {
                "host", "hostname", "url", "endpoint", "server", "baseurl",
            })
        if isinstance(value, list):
            return [self.json(item, field) for item in value]
        if isinstance(value, dict):
            result = {}
            for key, item in value.items():
                name = self.text(key, identifier=bool(_SCHEMA_KEY.fullmatch(key) or _RUN_ID.fullmatch(key)))
                unique = name
                index = 2
                while unique in result or (unique != key and unique in value):
                    unique = f"{name} [{index}]"
                    index += 1
                result[unique] = (self._replace("credentials", "[redacted]")
                                  if _secret_field(key) and item not in (None, "", "[redacted]")
                                  else self.json(item, key))
            return result
        return value

    def archive_names(self, names: Iterable[str], *, log_files: bool = False) -> dict[str, str]:
        paths = {name: name.split("/") for name in names}
        reserved = {part.casefold() for parts in paths.values() for part in parts}
        aliases: dict[tuple[str, str, str], str] = {}
        for name in sorted(paths):
            parts = paths[name]
            for index, part in enumerate(parts):
                leaf = index == len(parts) - 1
                prefix = suffix = ""
                if leaf and (log_files or parts[-2:-1] == ["handoffs"]):
                    stem, suffix = Path(part).stem, Path(part).suffix
                elif leaf and part.startswith("report."):
                    prefix, stem = "report.", part.removeprefix("report.")
                    ext = Path(part).suffix
                    if ext.removeprefix(".").casefold() in _FILE_SUFFIXES:
                        suffix = ext
                elif not leaf and part != "handoffs":
                    stem = part
                else:
                    continue
                alias = (part, prefix, suffix)
                if alias not in aliases:
                    job_id = parts[index - 1:index] in (["compare"], ["portal-jobs"]) and re.fullmatch(
                        r"[0-9a-f]{32}", stem,
                    )
                    identifier = bool(_RUN_ID.fullmatch(stem) or job_id)
                    if self.text(stem, identifier=identifier) == stem:
                        continue
                    number = len(aliases) + 1
                    replacement = f"{prefix}redacted-{number}{suffix}"
                    while replacement.casefold() in reserved:
                        number += 1
                        replacement = f"{prefix}redacted-{number}{suffix}"
                    aliases[alias] = replacement
                    reserved.add(replacement.casefold())
                parts[index] = aliases[alias]
        return {name: "/".join(parts) for name, parts in paths.items()}
