"""Client for the external eval platform. Platform runs use its own engines and versions."""

from __future__ import annotations

import json
import os
import re
import socket
import ssl
from base64 import b64encode
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from hashlib import sha256
from http.client import HTTPException
from math import isfinite
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, HTTPSHandler, Request, build_opener
from uuid import uuid4

from ases.eval_delivery import SLOT_FIELDS, ArtifactAPI, artifact_api
from ases.models import parse_base_url
from ases.privacy import SecretRedactor

ENGINES = ("opencode", "claude-code")
RUNS_PAGE_SIZE = 50
EVENTS_LIMIT = 50
ARCHIVE_EVENTS_LIMIT = 200
_MODELS_TIMEOUT_S = 2
_MAX_JSON_BYTES = 16 * 1024 * 1024
PREVIEW_BYTES = 2 * 1024 * 1024
REVIEW_BYTES = 32 * 1024 * 1024
DOWNLOAD_BYTES = 64 * 1024 * 1024
_LOGIN_REDIRECTS = {301, 302, 303, 307, 308}
_LOGIN_HINT = "平台要求单点登录跳转，请改用 token 或 Cookie。"
_CREDENTIAL_KEYS = {
    "authorization", "cookie", "set_cookie", "token", "access_token", "refresh_token", "id_token",
    "bearer_token", "api_key", "password", "credential", "credentials",
}


def public_message(message: str) -> str:
    """Shorten package labels echoed by the platform without changing protocol fields."""
    return re.sub(r"ases-(?:agent-)?([a-f0-9]{8})[a-f0-9]{4}(?![a-f0-9])", r"\1", message, flags=re.I)


class EvalPlatformError(ValueError):
    def __init__(self, message: str, *, status: int | None = None, unsent: bool = False,
                 http_status: int | None = None, field: str | None = None, code: str | None = None) -> None:
        super().__init__(public_message(message))
        self.status = status
        # True only when the request provably never reached the platform (no connection was made).
        self.unsent = unsent
        self.http_status = http_status
        self.field = field
        self.code = code


class KeepEndpoint(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


@dataclass(frozen=True, slots=True)
class EvalContent:
    data: bytes
    size: int | None
    clipped: bool

    @property
    def text(self) -> str:
        return self.data.decode("utf-8", errors="replace")

    def preview(self) -> dict:
        return {"text": self.text, "bytes": self.size, "clipped": self.clipped}


def _required_text(value: object, field: str) -> str:
    if not isinstance(value, str) or not value.strip() or any(ord(c) < 32 for c in value):
        raise EvalPlatformError(f"请填写有效的{field}。")
    return value.strip()


def _path_segment(value: str, field: str) -> str:
    ref = _required_text(value, field)
    if ref in {".", ".."} or "/" in ref or "\\" in ref:
        raise EvalPlatformError(f"{field}必须是单个标识符。")
    return quote(ref, safe="")


def _evaluation_id(value: int) -> int:
    if type(value) is not int or value < 1:
        raise EvalPlatformError("请填写正整数的 evaluation_id。")
    return value


def observation_segment(value: object, field: str) -> str:
    """Validate a platform-supplied ID or filename before using it in a URL."""
    if type(value) is int and value > 0:
        return str(value)
    if (not isinstance(value, str) or value in {"", ".", ".."} or value != value.strip() or len(value) > 255
            or any(c in "/\\%" or ord(c) < 32 or ord(c) == 127 or 0xD800 <= ord(c) <= 0xDFFF for c in value)):
        raise EvalPlatformError(f"{field}有误，请从平台返回的清单中选择。")
    return quote(value, safe="")


def _detail(raw: bytes) -> tuple[str, str | None]:
    if raw.strip() == b"missing_cli_package":
        return "执行侧缺少 cli_package。", "missing_cli_package"
    try:
        error = json.loads(raw)
    except (ValueError, UnicodeError, RecursionError):
        return "", None
    detail = error.get("detail") if isinstance(error, dict) else None
    # Older servers report the same rejection as a fixed detail instead of a code.
    codes = [item["code"] for item in (error, detail) if isinstance(item, dict) and "code" in item]
    if (codes and all(code == "missing_cli_package" for code in codes)
            or not codes and (error == "missing_cli_package"
                              or detail in ("missing_cli_package", "该版本在执行侧无 cli_package artifact，无法提交"))):
        return "执行侧缺少 cli_package。", "missing_cli_package"
    if isinstance(detail, list):
        lines = []
        for item in detail[:4]:
            if isinstance(item, dict) and isinstance(item.get("msg"), str):
                location = item.get("loc", [])
                fields = ".".join(str(x) for x in location if isinstance(x, (str, int))) if isinstance(location, list) else ""
                lines.append(f"{fields} {item['msg']}".strip())
        detail = "。".join(lines)
    return (detail if isinstance(detail, str) else ""), None


def platform_url(address: str) -> str:
    """Accept the address of any platform page, as copied from a browser."""
    try:
        url = parse_base_url(re.split(r"[?#]", address.strip(), maxsplit=1)[0])
    except ValueError:
        raise EvalPlatformError("请填写有效的 HTTP 或 HTTPS 平台地址。", field="base_url") from None
    path = url.path.rstrip("/")
    while suffix := next((suffix for suffix in ("/docs", "/redoc", "/openapi.json", "/api") if path.endswith(suffix)), None):
        path = path.removesuffix(suffix).rstrip("/")
    if not path and url.hostname not in {"127.0.0.1", "localhost", "::1"}:
        path = "/eval"
    elif path.startswith("/eval/"):
        path = "/eval"
    return urlunsplit((url.scheme, url.netloc, path, "", ""))


def eval_environment(base_url: str | None = None) -> dict[str, str]:
    return {"base_url": os.environ.get("ASES_EVAL_BASE_URL", "") if base_url is None else base_url,
            "token": os.environ.get("ASES_EVAL_TOKEN", ""), "cookie": os.environ.get("ASES_EVAL_COOKIE", ""),
            "ca_file": os.environ.get("ASES_EVAL_CA_FILE", "")}


def _shape_parts(value: object) -> Iterator[str]:
    if isinstance(value, dict):
        yield "{"
        for index, (key, item) in enumerate(value.items()):
            if index:
                yield ", "
            yield json.dumps(key[:200], ensure_ascii=False)
            if isinstance(item, (dict, list)):
                yield ": "
                yield from _shape_parts(item)
        yield "}"
    elif isinstance(value, list):
        yield "["
        for index, item in enumerate(value):
            if index:
                yield ", "
            yield from _shape_parts(item)
        yield "]"
    else:
        yield "…"


def _shape(value: object) -> str:
    preview = ""
    for piece in _shape_parts(value):
        preview += piece[:200 - len(preview)]
        if len(preview) >= 200:
            break
    return preview


def _nonempty_field(row: dict, key: str) -> bool:
    value = row.get(key)
    return isinstance(value, str) and bool(value.strip())


class EvalPlatform:
    def __init__(self, base_url: str, *, token: str = "", cookie: str = "", ca_file: str = "",
                 timeout_s: float = 30) -> None:
        self.base_url = platform_url(base_url)
        self.ca_file, self.timeout_s = ca_file, timeout_s
        self._artifact_api: ArtifactAPI | None = None
        self._headers = {"Accept": "application/json"}
        if token and cookie:
            raise EvalPlatformError("请只配置 ASES_EVAL_TOKEN 或 ASES_EVAL_COOKIE 中的一种鉴权方式。", field="auth")
        credential = token or cookie
        if credential and any(ord(c) < 32 or ord(c) > 126 for c in credential):
            raise EvalPlatformError("请检查鉴权凭据，去掉换行或其他无效字符。", field="credential")
        if token:
            self._headers["Authorization"] = f"Bearer {token}"
        if cookie:
            self._headers["Cookie"] = cookie
        cookie_values = (value.strip().strip('"') for entry in cookie.split(";")
                         if (value := entry.partition("=")[2]))
        self._redact = SecretRedactor(credential, secrets=cookie_values, credential_fields=True)
        try:
            context = ssl.create_default_context(cafile=ca_file or None)
        except (OSError, ValueError):
            raise EvalPlatformError("无法读取 CA 证书。请检查文件路径，确认证书为 PEM 格式。", field="ca_file") from None
        self._opener = build_opener(KeepEndpoint(), HTTPSHandler(context=context))

    def _public_json(self, data: object) -> object:
        if isinstance(data, dict):
            header = any(isinstance(data.get(field), str) and self._credential_key(data[field])
                         for field in ("key", "name"))
            return {self._redact.text(key): "[REDACTED]" if self._credential_key(key) or header and key == "value"
                    else self._public_json(value)
                    for key, value in data.items() if not any(0xD800 <= ord(c) <= 0xDFFF for c in key)}
        if isinstance(data, list):
            if len(data) == 2 and isinstance(data[0], str) and self._credential_key(data[0]):
                return [self._public_json(data[0]), "[REDACTED]"]
            return [self._public_json(value) for value in data]
        if isinstance(data, str):
            return self._redact.text(data).encode("utf-8", errors="replace").decode("utf-8")
        return None if type(data) is float and not isfinite(data) else data

    @staticmethod
    def _credential_key(key: str) -> bool:
        name = key.lower().replace("-", "_")
        return (name in _CREDENTIAL_KEYS or name.endswith(("_api_key", "_auth_token", "apikey"))
                or name in {"proxy_authorization", "accesstoken", "refreshtoken", "idtoken"})

    def _public_content(self, raw: bytes, *, clipped: bool) -> bytes:
        if not clipped and raw.lstrip().startswith((b"{", b"[")):
            try:
                value = json.loads(raw)
                public = self._public_json(value)
                if public != value:
                    return json.dumps(public, ensure_ascii=False, allow_nan=False).encode()
            except (ValueError, RecursionError):
                pass  # Logs and patches can contain arbitrary text, including incomplete JSON objects.
        return self._redact.bytes(raw, truncated=clipped)

    def public_settings(self) -> dict:
        auth = "bearer" if "Authorization" in self._headers else "cookie" if "Cookie" in self._headers else "none"
        return {"base_url": self._redact.text(self.base_url), "ca_file": self._redact.text(self.ca_file),
                "auth": auth, "has_credential": auth != "none"}

    @classmethod
    def from_env(cls, base_url: str | None = None) -> EvalPlatform | None:
        settings = eval_environment(base_url)
        return cls(**settings) if settings["base_url"].strip() else None

    def _request(self, path: str, *, payload: dict | None = None, file: Iterator[bytes] | None = None,
                 headers: dict[str, str] | None = None, from_origin: bool = False,
                 timeout_s: float | None = None, method: str | None = None,
                 max_bytes: int = _MAX_JSON_BYTES, content: bool = False, allow_empty: bool = False) -> object:
        body = file
        if payload is not None:
            body = json.dumps(payload).encode("utf-8")
        url = urlsplit(self.base_url)._replace(path=path).geturl() if from_origin else self.base_url + path
        request = Request(url, data=body, headers={**self._headers, **(headers or {})}, method=method)
        if payload is not None:
            request.add_header("Content-Type", "application/json")
        unknown = " 发起结果可能未知，请先查看平台记录再重试。" if path == "/api/runs" and payload is not None else ""
        if timeout_s is None:
            timeout_s = 120 if file is not None else self.timeout_s
        try:
            with self._opener.open(request, timeout=timeout_s) as response:
                http_status = response.status
                raw = response.read(max_bytes + 1)
                length = getattr(response, "headers", {}).get("Content-Length") if content else None
        except HTTPError as exc:
            code = None
            with exc:
                if exc.code in _LOGIN_REDIRECTS:
                    hint = _LOGIN_HINT
                else:
                    try:
                        detail, code = _detail(exc.read(8_192))
                        detail = " ".join(self._redact.text(detail).split())[:400]
                    except (HTTPException, OSError):
                        detail = ""
                    hint = detail or "请检查评测平台返回的状态。"
                    if exc.code in {401, 403}:
                        hint = f"请检查鉴权配置，确认凭据有效且有访问权限。{detail}"
            raise EvalPlatformError(f"评测平台返回 HTTP {exc.code}。{hint}" + (unknown if exc.code >= 500 else ""),
                                    status=exc.code, http_status=exc.code, code=code) from None
        except (HTTPException, OSError) as exc:
            reason = exc.reason if isinstance(exc, URLError) else exc
            certificate = isinstance(reason, ssl.SSLCertVerificationError)
            if isinstance(reason, socket.gaierror):
                hint = "找不到平台域名。请检查地址拼写，并确认已连接公司内网。"
            elif isinstance(reason, ConnectionRefusedError):
                hint = "平台拒绝连接。请检查端口，确认评测平台已启动。"
            elif isinstance(reason, ssl.SSLError):
                hint = "平台的安全连接失败。请检查 HTTPS 地址和 CA 证书。"
            elif isinstance(reason, TimeoutError):
                hint = "连接平台超时。请确认网络可用、平台地址正确后重试。"
            else:
                hint = "无法连接评测平台。请检查平台地址和公司内网连接。"
            unsent = certificate or isinstance(reason, (ConnectionRefusedError, socket.gaierror))
            raise EvalPlatformError(hint + ("" if unsent else unknown), status=502, unsent=unsent) from None
        clipped = len(raw) > max_bytes
        if content:
            size = int(length) if isinstance(length, str) and re.fullmatch(r"[0-9]{1,19}", length) else None
            size = max(size or 0, len(raw)) if size is not None or not clipped else None
            return EvalContent(self._public_content(raw[:max_bytes], clipped=clipped), size, clipped)
        if clipped:
            raise EvalPlatformError(f"平台响应超过 {max_bytes // (1024 * 1024)} MB。" + unknown,
                                    status=502, http_status=http_status)
        if allow_empty and not raw.strip():
            return {}
        try:
            return self._public_json(json.loads(raw))
        except (ValueError, UnicodeError, RecursionError):
            raise EvalPlatformError("平台没有返回有效的 JSON。请检查地址是否打开了登录页。" + unknown,
                                    status=502, http_status=http_status) from None

    def _object(self, path: str, **kwargs) -> dict:
        value = self._request(path, **kwargs)
        if not isinstance(value, dict):
            raise EvalPlatformError("评测平台返回的记录格式不兼容。", status=502)
        return value

    def _rows(self, path: str, *, valid_row: Callable[[dict], bool] | None = None,
              require_complete: bool = False) -> list[dict]:
        value = self._request(path)
        rows = value
        if isinstance(value, dict):
            rows = next((value[key] for key in ("items", "data", "results") if isinstance(value.get(key), list)), None)
        if not isinstance(rows, list) or any(not isinstance(row, dict) or valid_row is not None and not valid_row(row)
                                              for row in rows):
            shape = _shape(value)
            raise EvalPlatformError(f"平台返回了无法识别的列表格式。字段结构为 {shape}。请核对平台地址或联系平台管理员。",
                                    status=502, http_status=200)
        if require_complete and isinstance(value, dict):
            total = value.get("total")
            if value.get("has_more") or value.get("next") or total is not None and total != len(rows):
                raise EvalPlatformError("平台只返回了部分记录，无法核实。", status=502)
        return rows

    def suites(self) -> list[dict]:
        return self._rows("/api/eval-sets", valid_row=lambda row: _nonempty_field(row, "slug"))

    def tasks(self, suite: str) -> list[dict]:
        return self._rows(f"/api/eval-sets/{_path_segment(suite, '评测集')}/tasks")

    def versions(self) -> list[dict]:
        return self._rows("/api/versions?limit=1000", valid_row=lambda row: _nonempty_field(row, "label"))

    def artifact_contract(self) -> ArtifactAPI:
        if self._artifact_api is None:
            try:
                schema = self._object("/openapi.json", timeout_s=min(self.timeout_s, 3))
            except EvalPlatformError:
                # The original API exposes only multipart field "file" and no artifact listing.
                schema = {}
            self._artifact_api = artifact_api(schema)
        return self._artifact_api

    def version_artifacts(self, version: str) -> list | dict | None:
        ref = _path_segment(version, "版本")
        prefix = "/api/v1" if self.artifact_contract().v1 else "/api"
        try:
            rows = self._read_observation(f"{prefix}/versions/{ref}/artifacts", max_bytes=PREVIEW_BYTES)
        except EvalPlatformError as exc:
            if exc.http_status == 404:
                return None
            raise
        if not isinstance(rows, (list, dict)):
            raise EvalPlatformError("无法读取平台返回的版本产物清单。", status=502)
        return rows

    def verify_cli_download(self, version: str, item: dict, digest: str, size: int) -> bool | None:
        """Hash raw bytes in place. Never follow a listing URL or treat the executable as a log."""
        ref = _path_segment(version, "版本")
        typed = f"/api/versions/{ref}/artifacts/cli_package"
        ident = item.get("artifact_id", item.get("id"))
        if item.get("download") in (typed, "/eval" + typed, self.base_url + typed):
            path = typed
        elif ident is not None:
            path = f"/api/v1/artifacts/{observation_segment(ident, '产物编号')}/download"
        else:
            return None
        request = Request(self.base_url + path, headers={**self._headers, "Accept": "application/octet-stream",
                                                        "Accept-Encoding": "identity"})
        result = sha256()
        remaining = size
        try:
            with self._opener.open(request, timeout=120) as response:
                if response.status in (408, 429) or response.status >= 500:
                    raise EvalPlatformError("暂时无法回读程序包，稍后重试。", status=response.status,
                                            http_status=response.status)
                if response.status != 200:
                    return False
                while block := response.read(min(1024 * 1024, remaining + 1)):
                    remaining -= len(block)
                    if remaining < 0:
                        return False
                    result.update(block)
        except HTTPError as exc:
            exc.close()
            raise EvalPlatformError("无法回读 cli_package，未下发。", status=exc.code, http_status=exc.code) from None
        except (HTTPException, OSError):
            raise EvalPlatformError("暂时无法回读程序包，稍后重试。", status=502) from None
        return remaining == 0 and result.hexdigest() == digest

    def models(self) -> list[str]:
        """Read the optional model list from the gateway on the platform's origin."""
        return list(self.model_windows())

    def model_windows(self) -> dict[str, int | None]:
        """Model availability and advertised total context. An absent limit stays unknown."""
        try:
            data = self._object("/llm/v1/models", from_origin=True, timeout_s=min(self.timeout_s, _MODELS_TIMEOUT_S))
        except EvalPlatformError:
            return {}
        rows = data.get("data")
        if not isinstance(rows, list):
            return {}
        result = {}
        for row in rows:
            if isinstance(row, dict) and _nonempty_field(row, "id"):
                fields = ("context_window", "context_length", "max_model_len", "max_context_length")
                for field in fields:
                    n = row.get(field)
                    if isinstance(n, str) and n.isascii() and n.isdigit() and len(n) <= 12:
                        n = int(n)
                    if type(n) is int and n > 0:
                        result[row["id"].strip()] = n
                        break
                else:
                    result[row["id"].strip()] = None
        return result

    def register_version(self, label: str, engine: str, *, commit_sha: str | None = None,
                         notes: str | None = None) -> dict:
        if engine not in ENGINES:
            raise EvalPlatformError("请选择平台支持的 OpenCode 或 Claude Code 引擎。")
        data = {"label": _required_text(label, "版本标签"), "engine": engine}
        if commit_sha is not None:
            data["commit_sha"] = _required_text(commit_sha, "提交哈希")
        if notes is not None:
            data["notes"] = _required_text(notes, "版本说明")
        return self._object("/api/versions", payload=data)

    def upload_binary(self, version: str, path: Path, *, contract: ArtifactAPI = ArtifactAPI()) -> dict:
        ref = _path_segment(version, "版本")
        if not path.is_file():
            raise EvalPlatformError("找不到要上传的程序文件。", status=422)
        with path.open("rb") as file:
            if contract.method not in ("POST", "PUT") or ((contract.method == "PUT" or contract.raw) and not contract.path_kind):
                raise EvalPlatformError("平台上传方式不受支持。", status=422)
            if contract.path_kind:
                target = f"/api/versions/{ref}/artifacts/cli_package"
            else:
                query = "?" + urlencode({contract.query: "cli_package"}) if contract.query in SLOT_FIELDS else ""
                api = "/api/v1" if contract.v1 else "/api"
                target = f"{api}/versions/{ref}/artifacts{query}"
            if contract.json_base64:
                # Keep 95 MB executables out of JSON buffers. Except for the
                # final chunk, every input block must be a multiple of three.
                metadata = {"kind": "cli_package", "filename": path.name, "encoding": "base64",
                            "mime": "application/octet-stream"}
                prefix = json.dumps(metadata).encode("ascii")[:-1] + b',"content":"'
                suffix = b'"}'
                size = os.fstat(file.fileno()).st_size
                length = len(prefix) + 4 * ((size + 2) // 3) + len(suffix)

                def encoded() -> Iterator[bytes]:
                    yield prefix
                    while block := file.read(3 * 256 * 1024):
                        yield b64encode(block)
                    yield suffix

                return self._object(target, file=encoded(), method=contract.method, allow_empty=contract.listing,
                                    headers={"Content-Type": "application/json", "Content-Length": str(length)})
            if contract.raw:
                headers = {"Content-Type": "application/octet-stream", "Content-Length": str(os.fstat(file.fileno()).st_size)}
                return self._object(target, file=iter(lambda: file.read(1024 * 1024), b""), headers=headers,
                                    method=contract.method, allow_empty=contract.listing)
            name = quote(path.name)
            boundary = uuid4().hex
            field = "cli_package" if contract.file_field == "cli_package" else "file"
            begin = (f'--{boundary}\r\nContent-Disposition: form-data; name="{field}"; filename="{name}"\r\n'
                     'Content-Type: application/octet-stream\r\n\r\n').encode("ascii")
            form = "kind" if contract.implicit_kind else contract.form
            if form in SLOT_FIELDS:
                begin = (f'--{boundary}\r\nContent-Disposition: form-data; name="{form}"\r\n\r\n'
                         'cli_package\r\n').encode("ascii") + begin
            end = f"\r\n--{boundary}--\r\n".encode("ascii")
            length = len(begin) + os.fstat(file.fileno()).st_size + len(end)

            def chunks() -> Iterator[bytes]:
                yield begin
                while block := file.read(1024 * 1024):
                    yield block
                yield end

            headers = {"Content-Type": f"multipart/form-data; boundary={boundary}", "Content-Length": str(length)}
            return self._object(target, file=chunks(), headers=headers, method=contract.method,
                                allow_empty=contract.listing and contract.selects_cli)

    @staticmethod
    def submission(data: dict, *, version_required: bool = True) -> dict:
        if data.keys() - {"eval_set", "version", "model", "agent_engine", "variant", "repeats", "tasks", "label",
                          "start_judge", "kind", "remark"}:
            raise EvalPlatformError("评测提交包含未知字段。")
        payload = {key: _required_text(data.get(key), label) for key, label in
                   (("eval_set", "评测集"), ("model", "大模型名称"), ("agent_engine", "智能体类型"))}
        if version_required or "version" in data:
            payload["version"] = _required_text(data.get("version"), "平台上的智能体程序")
        if payload["agent_engine"] not in ENGINES:
            raise EvalPlatformError("请选择 OpenCode 或 Claude Code 执行引擎。")
        for key, label in (("variant", "变体"), ("label", "运行标签"), ("kind", "评测类型"), ("remark", "备注")):
            if key in data:
                payload[key] = _required_text(data[key], label)
        repeats = data.get("repeats", [1])
        if not isinstance(repeats, list) or not repeats or any(
            type(n) is not int or not 1 <= n < 2**63 for n in repeats
        ):
            raise EvalPlatformError("重复序号必须是 64 位正整数列表。")
        payload["repeats"] = list(dict.fromkeys(repeats))
        if "tasks" in data:
            if not isinstance(data["tasks"], list):
                raise EvalPlatformError("题目必须是题目 ID 列表。")
            tasks = [_required_text(item, "题目 ID") for item in data["tasks"]]
            if tasks:
                payload["tasks"] = list(dict.fromkeys(tasks))
        if "start_judge" in data:
            if type(data["start_judge"]) is not bool:
                raise EvalPlatformError("自动判题必须选择开启或关闭。")
            payload["start_judge"] = data["start_judge"]
        return payload

    def submit(self, data: dict) -> dict:
        """Direct submissions use the same gate as the durable task queue."""
        from ases.eval_dispatch import Unlock, authorize

        data = data.copy()
        unlock = Unlock.from_portal(data.pop("holdout", None))
        spec = self.submission(data)
        authorized_suite = authorize(self, spec, unlock)
        unlock.record()
        return self._post_authorized_round(spec, authorized_suite=authorized_suite)

    def _post_authorized_round(self, spec: dict, *, authorized_suite: str | None = None) -> dict:
        """Send or replay only a previously authorized round. Never expand its frozen tasks."""
        from ases import eval_holdout as policy

        payload = self.submission(spec)
        slug = payload["eval_set"]
        if slug in (policy.DIAG, policy.HOLDOUT):
            tasks = payload.get("tasks")
            if not tasks or policy.split_ids(tasks)[slug.partition("#")[2]] != sorted(tasks):
                raise EvalPlatformError("分半题单必须指定已冻结且属于这半份的题目，未下发。", status=403)
        if slug != authorized_suite or slug == policy.PRO_V2:
            raise EvalPlatformError("本轮缺少对应题单的下发授权。", status=403)
        payload["eval_set"] = policy.platform_suite(slug)
        receipt = self._object("/api/runs", payload=payload)
        ids = {key: receipt[key] for key in ("id", "evaluation_id")
               if type(receipt.get(key)) is int and 0 < receipt[key] < 2**63}
        if not ids:
            raise EvalPlatformError("平台未返回运行编号。请先查看平台运行记录，再决定是否重试。", status=502)
        return {**ids, **{k: receipt[k] for k in ("label", "status") if isinstance(receipt.get(k), str)}}

    def runs(self, *, suite: str | None = None, page: int = 1) -> list[dict]:
        if type(page) is not int or page < 1:
            raise EvalPlatformError("运行列表页码必须是正整数。")
        query = {"page": page, "limit": RUNS_PAGE_SIZE}
        if suite is not None:
            query["eval_set"] = _required_text(suite, "评测集")
        return self._rows("/api/runs?" + urlencode(query),
                          valid_row=lambda row: bool(row.keys() & {"id", "evaluation_id", "model"}))

    def recent_runs(self) -> list[dict]:
        history = []
        for page in range(1, 4):
            rows = self.runs(page=page)
            history.extend(rows)
            if len(rows) < RUNS_PAGE_SIZE:
                break
        return history

    def run(self, evaluation_id: int) -> dict:
        return self._object(f"/api/runs/{_evaluation_id(evaluation_id)}")

    def attempts(self, evaluation_id: int) -> list[dict]:
        return self._rows(f"/api/runs/{_evaluation_id(evaluation_id)}/attempts")

    def events(self, evaluation_id: int) -> list[dict]:
        return self._rows(f"/api/runs/{_evaluation_id(evaluation_id)}/events?limit={EVENTS_LIMIT}",
                          require_complete=True)

    @staticmethod
    def _attempt_path(evaluation_id: int, attempt_id: object) -> str:
        return f"/api/runs/{_evaluation_id(evaluation_id)}/attempts/{observation_segment(attempt_id, '答题记录编号')}"

    def _read_observation(self, path: str, **kwargs) -> object:
        try:
            return self._request(path, **kwargs)
        except EvalPlatformError as exc:
            if exc.status == 404:
                message = "平台还没有这份记录，请稍后再看。"
            elif exc.status in {301, 302, 303, 307, 308, 401, 403}:
                message = "平台拒绝读取这份记录，请检查连接设置。"
            else:
                message = "暂时无法读取这份记录，请稍后重试。"
            raise EvalPlatformError(message, status=exc.status, http_status=exc.http_status, unsent=exc.unsent) from None

    def _observability_rows(self, path: str, *keys: str) -> list:
        rows = self._read_observation(path, max_bytes=PREVIEW_BYTES)
        if isinstance(rows, dict):
            rows = next((rows[key] for key in (*keys, "items", "data", "results") if isinstance(rows.get(key), list)), None)
        if not isinstance(rows, list):
            raise EvalPlatformError("无法读取平台返回的清单。", status=502)
        return rows

    def _content(self, path: str, *, download: bool) -> EvalContent:
        return self._read_observation(path, content=True, headers={"Accept": "*/*", "Accept-Encoding": "identity"},
                                      max_bytes=DOWNLOAD_BYTES if download else PREVIEW_BYTES)

    def review_json(self, evaluation_id: int, record: str, *, aid: str, item: str | int | None = None) -> object:
        """Read one bounded attempt document on the background review thread."""
        path = self._attempt_path(evaluation_id, aid)
        if record == "rounds" and item is None:
            path += "/rounds"
        elif ((record == "artifacts" and item is not None) or
              (record == "model-io" and item in ("turns.json", "turns-incremental.json"))):
            path += f"/{record}/{observation_segment(item, '文件编号')}"
        else:
            raise EvalPlatformError("无法分析这类记录。", status=400)
        return self._read_observation(path, headers={"Accept": "*/*", "Accept-Encoding": "identity"},
                                      max_bytes=REVIEW_BYTES)

    def archive_chunks(self, evaluation_id: int, record: str, *, aid: str | None = None,
                       item: str | int | None = None) -> Iterator[bytes]:
        """Stream original response bodies only for the local raw log archive.

        No caller-supplied URLs, redirects, request headers, or HTTP error bodies.
        Ordinary previews and individual downloads still use _public_content.
        """
        path = f"/api/runs/{_evaluation_id(evaluation_id)}"
        if aid is None and item is None and record in ("run", "log", "events", "attempts"):
            path += {"run": "", "log": "/log", "events": f"/events?limit={ARCHIVE_EVENTS_LIMIT}",
                     "attempts": "/attempts"}[record]
        elif aid is not None and record in ("artifacts", "model-io", "rounds", "tests"):
            path = self._attempt_path(evaluation_id, aid) + "/" + record
            if item is not None:
                if record not in ("artifacts", "model-io"):
                    raise EvalPlatformError("该记录没有子文件。", status=400)
                path += "/" + observation_segment(item, "文件编号")
        else:
            raise EvalPlatformError("无法导出这类记录。", status=400)
        request = Request(self.base_url + path, headers={**self._headers, "Accept": "*/*", "Accept-Encoding": "identity"})
        try:
            with self._opener.open(request, timeout=self.timeout_s) as response:
                expected = response.headers.get("Content-Length", "")
                received = 0
                while block := response.read(256 * 1024):
                    received += len(block)
                    yield block
                if response.status == 206 or (re.fullmatch(r"[0-9]{1,19}", expected) and received != int(expected)):
                    raise EvalPlatformError("原始记录未取全。", status=502)
        except HTTPError as exc:
            exc.close()
            raise EvalPlatformError("原始记录不可用。", status=502, http_status=exc.code) from None
        except (OSError, HTTPException) as exc:
            raise EvalPlatformError("读取原始记录时连接中断。", status=502) from exc

    def artifacts(self, evaluation_id: int, attempt_id: object) -> list[dict]:
        return [row for row in self._observability_rows(self._attempt_path(evaluation_id, attempt_id) + "/artifacts",
                                                       "artifacts") if isinstance(row, dict)]

    def artifact(self, evaluation_id: int, attempt_id: object, artifact_id: object, *, download: bool = False) -> EvalContent:
        ident = observation_segment(artifact_id, "产物编号")
        return self._content(f"{self._attempt_path(evaluation_id, attempt_id)}/artifacts/{ident}", download=download)

    def model_io(self, evaluation_id: int, attempt_id: object) -> list:
        return self._observability_rows(self._attempt_path(evaluation_id, attempt_id) + "/model-io", "files", "model_io")

    def model_io_file(self, evaluation_id: int, attempt_id: object, name: str, *, download: bool = False) -> EvalContent:
        file = observation_segment(name, "文件名")
        return self._content(f"{self._attempt_path(evaluation_id, attempt_id)}/model-io/{file}", download=download)

    def rounds(self, evaluation_id: int, attempt_id: object, *, download: bool = False) -> EvalContent:
        return self._content(self._attempt_path(evaluation_id, attempt_id) + "/rounds", download=download)

    def tests(self, evaluation_id: int, attempt_id: object) -> list[dict]:
        return [row for row in self._observability_rows(self._attempt_path(evaluation_id, attempt_id) + "/tests", "tests")
                if isinstance(row, dict)]

    def run_log(self, evaluation_id: int, *, download: bool = False) -> EvalContent:
        suffix = "" if download else "?tail=100"
        content = self._content(f"/api/runs/{_evaluation_id(evaluation_id)}/log{suffix}", download=download)
        if not content.clipped and content.data.lstrip().startswith(b"{"):
            try:
                wrapped = json.loads(content.data)
            except (ValueError, RecursionError):
                return content
            if isinstance(wrapped, dict) and isinstance(wrapped.get("log"), str):
                raw = self._redact.bytes(wrapped["log"].encode("utf-8", errors="replace"))
                return EvalContent(raw, len(raw), False)
        return content

    def abort(self, evaluation_id: int) -> dict:
        return self._object(f"/api/runs/{_evaluation_id(evaluation_id)}", payload={"status": "aborted"},
                            method="PATCH", allow_empty=True, max_bytes=PREVIEW_BYTES)
