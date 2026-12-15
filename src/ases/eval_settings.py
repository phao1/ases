"""Private connection settings and diagnostics for the local portal."""

from __future__ import annotations

import json
import os
import socket
from collections.abc import Iterator
from dataclasses import asdict, dataclass, field
from hashlib import sha256
from pathlib import Path
from threading import Lock

from ases import platform
from ases.eval_platform import EvalPlatform, EvalPlatformError, eval_environment, platform_url
from ases.eval_tasks import EvalTasks

_AUTH_CODES = {301, 302, 303, 307, 308, 401, 403}
_NO_ADDRESS = "请填写平台地址，或检查地址和端口后重新测试。"
_CHECKS = {
    "address": "地址能连通", "auth": "鉴权", "suites": "读取评测集",
    "versions": "读取智能体版本", "runs": "读取历史运行",
}

# Only the approved HTTPS endpoint may be used for a fresh local installation.
# A random DNS search suffix must never become a target for program uploads.
_DEFAULT_ENDPOINT_SHA256 = "97ef8dd06b7087b6a4b6195c134bd138e1f31cf0fc1af3a50edc43bd499922fb"


def _local_domains() -> Iterator[str]:
    """Use local machine settings only. No DNS queries, address probes or directory lookups."""
    yield os.environ.get("USERDNSDOMAIN", "")
    yield from os.environ.get("LOCALDOMAIN", "").split()
    try:
        yield socket.gethostname().partition(".")[2]
    except OSError:
        pass
    if os.name == "nt":
        import winreg

        root = r"SYSTEM\CurrentControlSet\Services\Tcpip\Parameters"

        def network_keys() -> Iterator[str]:
            yield root
            # A VPN can supply a connection-specific suffix without changing the Windows domain.
            interfaces = root + r"\Interfaces"
            try:
                with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, interfaces) as key:
                    for index in range(winreg.QueryInfoKey(key)[0]):
                        yield interfaces + "\\" + winreg.EnumKey(key, index)
            except OSError:
                pass

        for path in network_keys():
            try:
                with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path) as key:
                    for field in ("Domain", "DhcpDomain", "SearchList"):
                        try:
                            value, _ = winreg.QueryValueEx(key, field)
                        except OSError:
                            continue
                        if isinstance(value, str):
                            yield from value.replace(",", " ").split()
            except OSError:
                continue
    else:
        try:
            with open("/etc/resolv.conf", encoding="ascii", errors="replace") as stream:
                for line in stream:
                    parts = line.partition("#")[0].split()
                    if parts and parts[0] in ("search", "domain"):
                        yield from parts[1:]
        except OSError:
            pass


def default_platform(history: set[str]) -> str | None:
    """Recognize the pinned endpoint from past jobs or local network settings."""
    for address in history:
        if address.isascii() and sha256(address.encode()).hexdigest() == _DEFAULT_ENDPOINT_SHA256:
            return address
    for domain in _local_domains():
        if not domain.isascii():
            continue
        labels = domain.lower().strip(".").split(".")
        if len(labels) < 2:
            continue
        address = f"https://rsi.rnd.{'.'.join(labels[-2:])}/eval"
        if sha256(address.encode()).hexdigest() == _DEFAULT_ENDPOINT_SHA256:
            return address
    return None


@dataclass(frozen=True)
class EvalSettings:
    base_url: str
    auth: str
    credential: str = field(repr=False)
    ca_file: str

    @classmethod
    def parse(cls, data: object, saved: EvalSettings | None = None) -> EvalSettings:
        if (not isinstance(data, dict) or data.keys() - {"base_url", "auth", "credential", "ca_file"}
                or any(not isinstance(value, str) for value in data.values())):
            raise EvalPlatformError("请填写平台地址、鉴权方式和所需的凭据。")
        address = platform_url(data.get("base_url", ""))
        auth = data.get("auth", "none")
        credential = data.get("credential", "").strip()
        if auth not in {"none", "bearer", "cookie"}:
            raise EvalPlatformError("请选择一种有效的鉴权方式。", field="auth")
        if auth == "none":
            credential = ""
        elif not credential:
            if saved is None or (address, auth) != (saved.base_url, saved.auth):
                raise EvalPlatformError("请填写所选鉴权方式的凭据。更换平台地址时须重新填写。", field="credential")
            credential = saved.credential
        return cls(address, auth, credential, data.get("ca_file", "").strip())

    def client(self, *, timeout_s: float = 30, environment: dict[str, str] | None = None) -> EvalPlatform:
        token = self.credential if self.auth == "bearer" else ""
        cookie = self.credential if self.auth == "cookie" else ""
        ca_file = self.ca_file
        if environment is not None:
            if environment["token"] or environment["cookie"]:
                token, cookie = environment["token"], environment["cookie"]
            ca_file = environment["ca_file"] or ca_file
        return EvalPlatform(self.base_url, token=token, cookie=cookie, ca_file=ca_file, timeout_s=timeout_s)


def _check_connection(client: EvalPlatform) -> dict[str, tuple[bool, str]]:
    checks: dict[str, tuple[bool, str]] = {}
    for step, read, unit in (("suites", client.suites, "套评测集"), ("versions", client.versions, "个智能体版本"),
                              ("runs", client.runs, "条历史运行（第 1 页）")):
        try:
            rows = read()
        except EvalPlatformError as exc:
            status = exc.http_status
            if status is None and "address" not in checks:
                return dict.fromkeys(_CHECKS, (False, "无法访问平台。请检查地址后重新测试。")) | {
                    "address": (False, str(exc)),
                }
            checks["address"] = True, "已收到平台响应。"
            if status in _AUTH_CODES:
                checks["auth"] = False, str(exc)
                for pending in ("suites", "versions", "runs"):
                    checks.setdefault(pending, (False, "请先修正鉴权方式或凭据，再重新测试。"))
                break
            checks[step] = (False, str(exc) if status in {None, 200}
                            else f"平台返回 HTTP {status}。请核对平台地址，或联系平台管理员。")
        else:
            checks["address"] = True, "已收到平台响应。"
            checks["auth"] = True, "平台允许访问。"
            checks[step] = True, f"读到 {len(rows)} {unit}。"
    checks.setdefault("auth", (False, "未能确认鉴权。请核对平台地址，并检查平台是否需要登录。"))
    return checks


class EvalConnection:
    def __init__(self, path: Path, tasks: EvalTasks, *, base_url: str | None = None,
                 client: EvalPlatform | None = None, auto_connect: bool = False) -> None:
        self.path, self.tasks = path, tasks
        self._lock = Lock()
        self._environment = eval_environment(base_url)
        self._override = client
        self._startup_source = "startup" if client is not None or base_url is not None else "environment"
        self._saved: EvalSettings | None = None
        self._automatic: EvalSettings | None = None
        self._previous: dict[str, EvalSettings] = {}
        self._file_issue = ""
        try:
            with platform.open_regular(path) as stream:
                data = json.load(stream)
            previous = data.pop("previous", []) if isinstance(data, dict) else []
            self._saved = EvalSettings.parse(data)
            if not isinstance(previous, list):
                raise ValueError
            pending = tasks.pending_endpoints(include_finished=True)
            for row in previous:
                settings = EvalSettings.parse(row)
                if settings.base_url in pending:
                    self._previous[settings.base_url] = settings
        except FileNotFoundError:
            pass
        except (OSError, ValueError, RecursionError):
            self._file_issue = "无法读取本机保存的评测平台设置。请在门户重新填写并保存。"
        if (auto_connect and client is None and base_url is None and not self._environment["base_url"]
                and self._saved is None and not self._file_issue
                and (address := default_platform(tasks.pending_endpoints(include_finished=True)))):
            # Never attach ambient bearer tokens or cookies to a discovered address.
            self._automatic = EvalSettings(address, "none", "", self._environment["ca_file"])
        self._activate()

    def _activate(self, local_client: EvalPlatform | None = None) -> None:
        env = self._environment
        has_address = bool(env["base_url"].strip())
        apply_env = not has_address and any(env[key] for key in ("token", "cookie", "ca_file"))
        use_startup = self._override is not None or has_address or apply_env and self._saved is not None
        self._source = self._startup_source if use_startup else "local" if self._saved else "none"
        self._issue = ""
        active = None
        try:
            if self._override is not None:
                active = self._override
            elif has_address:
                active = self.tasks.client or EvalPlatform(**env)
            elif self._saved is not None:
                if apply_env:
                    active = self._saved.client(environment=env)
                else:
                    active = local_client or self._saved.client()
            elif self._automatic is not None:
                self._source = "automatic"
                active = self._automatic.client()
        except EvalPlatformError as exc:
            self._issue = str(exc)
        previous = {}
        for address, settings in self._previous.items():
            try:
                # Credentials supplied for the current connection must not migrate to older endpoints.
                previous[address] = self.tasks.client_for(address) or settings.client()
            except EvalPlatformError:
                continue  # The job remains in SQLite even when its original connection cannot be restored.
        self.tasks.set_client(active, previous=previous)

    def _public(self) -> dict:
        client = self.tasks.client
        fields = (client.public_settings() if client is not None
                  else {"base_url": "", "auth": "none", "ca_file": "", "has_credential": False})
        return {"source": self._source, "configured": client is not None, **fields,
                "issue": self._issue or self._file_issue}

    def public(self) -> dict:
        with self._lock:
            return self._public()

    def test(self, data: dict) -> dict:
        with self._lock:
            saved = self._saved
        try:
            settings = EvalSettings.parse(data, saved)
            client = settings.client(timeout_s=5)
        except EvalPlatformError as exc:
            # The endpoint and its authentication have yet to be reached.
            checks = dict.fromkeys(_CHECKS, (False, _NO_ADDRESS))
            slot = "auth" if exc.field in {"auth", "credential"} else "address"
            checks[slot] = False, str(exc)
        else:
            checks = _check_connection(client)
        return {"ok": all(ok for ok, _ in checks.values()),
                "steps": [{"id": step, "label": label, "ok": checks[step][0], "reason": checks[step][1]}
                          for step, label in _CHECKS.items()]}

    def save(self, data: dict) -> dict:
        with self._lock:
            settings = EvalSettings.parse(data, self._saved)
            client = settings.client()
            previous = self._previous.copy()
            pending = self.tasks.pending_endpoints(include_finished=True)
            prior = self._saved or self._automatic
            if prior and prior.base_url in pending:
                previous[prior.base_url] = prior
            previous = {address: value for address, value in previous.items()
                        if address in pending and address != settings.base_url}
            record = {**asdict(settings), "previous": [asdict(value) for value in previous.values()]}
            try:
                platform.atomic_write_text(self.path, json.dumps(record, ensure_ascii=False) + "\n", mode=0o600)
            except OSError:
                raise EvalPlatformError("无法保存连接设置。请确认门户的任务目录可写。", status=502) from None
            self._saved, self._previous, self._file_issue = settings, previous, ""
            self._activate(client)
            return self._public()

    def submit(self, data: dict, *, request_id: str | None) -> str:
        # Serialize job creation with replacing the active connection on disk.
        with self._lock:
            return self.tasks.submit(data, request_id=request_id)

    def retry_pair(self, source: str, *, after_repair: bool = False) -> str:
        with self._lock:
            return self.tasks.retry_pair(source, after_repair=after_repair)
