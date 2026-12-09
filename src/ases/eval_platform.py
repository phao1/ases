"""Client for the external eval platform. Platform runs use its own engines and versions."""

from __future__ import annotations

import json
import os
import socket
import ssl
from http.client import HTTPException
from pathlib import Path
from typing import BinaryIO
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlunsplit
from urllib.request import HTTPRedirectHandler, HTTPSHandler, Request, build_opener

from ases.models import parse_base_url
from ases.privacy import SecretRedactor

ENGINES = ("opencode", "claude-code")
RUNS_PAGE_SIZE = 50
_MAX_JSON_BYTES = 16 * 1024 * 1024


class EvalPlatformError(ValueError):
    def __init__(self, message: str, *, status: int | None = None, unsent: bool = False) -> None:
        super().__init__(message)
        self.status = status
        # True only when the request provably never reached the platform (no connection was made).
        self.unsent = unsent


class _KeepEndpoint(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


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


def _detail(raw: bytes) -> str:
    try:
        error = json.loads(raw)
    except (ValueError, UnicodeError, RecursionError):
        return ""
    detail = error.get("detail") if isinstance(error, dict) else None
    if isinstance(detail, list):
        lines = []
        for item in detail[:4]:
            if isinstance(item, dict) and isinstance(item.get("msg"), str):
                location = item.get("loc", [])
                fields = ".".join(str(x) for x in location if isinstance(x, (str, int))) if isinstance(location, list) else ""
                lines.append(f"{fields} {item['msg']}".strip())
        detail = "。".join(lines)
    return " ".join(detail.split())[:400] if isinstance(detail, str) else ""


class EvalPlatform:
    def __init__(self, base_url: str, *, token: str = "", cookie: str = "", ca_file: str = "") -> None:
        try:
            url = parse_base_url(base_url.strip())
        except ValueError:
            raise EvalPlatformError("评测平台地址必须是有效的 HTTP 或 HTTPS URL。") from None
        path = url.path.rstrip("/")
        for suffix in ("/docs", "/openapi.json", "/api"):
            if path.endswith(suffix):
                path = path.removesuffix(suffix)
                break
        self.base_url = urlunsplit((url.scheme, url.netloc, path or "/eval", "", ""))
        self._headers = {"Accept": "application/json"}
        if token and cookie:
            raise EvalPlatformError("请只配置 ASES_EVAL_TOKEN 或 ASES_EVAL_COOKIE 中的一种鉴权方式。")
        credential = token or cookie
        if credential and any(ord(c) < 32 or ord(c) > 126 for c in credential):
            raise EvalPlatformError("评测平台鉴权配置包含无效字符。")
        if token:
            self._headers["Authorization"] = f"Bearer {token}"
        if cookie:
            self._headers["Cookie"] = cookie
        self._redact = SecretRedactor(credential)
        try:
            context = ssl.create_default_context(cafile=ca_file or None)
        except (OSError, ValueError):
            raise EvalPlatformError("无法加载评测平台的 CA 证书。请检查 ASES_EVAL_CA_FILE。") from None
        self._opener = build_opener(_KeepEndpoint(), HTTPSHandler(context=context))

    @classmethod
    def from_env(cls, base_url: str | None = None) -> EvalPlatform | None:
        address = base_url if base_url is not None else os.environ.get("ASES_EVAL_BASE_URL", "")
        if not address.strip():
            return None
        return cls(address, token=os.environ.get("ASES_EVAL_TOKEN", ""), cookie=os.environ.get("ASES_EVAL_COOKIE", ""),
                   ca_file=os.environ.get("ASES_EVAL_CA_FILE", ""))

    def _request(self, path: str, *, payload: dict | None = None, file: BinaryIO | None = None,
                 headers: dict[str, str] | None = None) -> object:
        body = file
        if payload is not None:
            body = json.dumps(payload).encode("utf-8")
        request = Request(self.base_url + path, data=body, headers={**self._headers, **(headers or {})})
        if payload is not None:
            request.add_header("Content-Type", "application/json")
        unknown = " 发起结果可能未知，请先查看平台记录再重试。" if body is not None else ""
        try:
            with self._opener.open(request, timeout=120 if file is not None else 30) as response:
                raw = response.read(_MAX_JSON_BYTES + 1)
        except HTTPError as exc:
            with exc:
                try:
                    detail = _detail(exc.read(8_192))
                except (HTTPException, OSError):
                    detail = ""
            if exc.code in {301, 302, 303, 307, 308, 401, 403}:
                hint = "请检查平台地址、内网访问和鉴权配置。"
            else:
                hint = self._redact.text(detail) or "请检查评测平台返回的状态。"
            raise EvalPlatformError(f"评测平台返回 HTTP {exc.code}。{hint}" + (unknown if exc.code >= 500 else ""),
                                    status=exc.code) from None
        except (HTTPException, OSError) as exc:
            reason = exc.reason if isinstance(exc, URLError) else exc
            certificate = isinstance(reason, ssl.SSLCertVerificationError)
            hint = ("证书校验失败。请检查平台证书或 ASES_EVAL_CA_FILE。" if certificate
                    else "无法连接评测平台。请检查接口地址和公司内网连接。")
            unsent = certificate or isinstance(reason, (ConnectionRefusedError, socket.gaierror))
            raise EvalPlatformError(hint + ("" if unsent else unknown), status=502, unsent=unsent) from None
        if len(raw) > _MAX_JSON_BYTES:
            raise EvalPlatformError("平台响应超过 16 MB。" + unknown, status=502)
        try:
            return self._redact.json(json.loads(raw))
        except (ValueError, UnicodeError, RecursionError):
            raise EvalPlatformError("平台没有返回有效的 JSON。请检查是否进入了登录页。" + unknown, status=502) from None

    def _object(self, path: str, **kwargs) -> dict:
        value = self._request(path, **kwargs)
        if not isinstance(value, dict):
            raise EvalPlatformError("评测平台返回的记录格式不兼容。", status=502)
        return value

    def _rows(self, path: str) -> list[dict]:
        value = self._request(path)
        if not isinstance(value, list) or any(not isinstance(row, dict) for row in value):
            raise EvalPlatformError("评测平台返回的列表格式不兼容。", status=502)
        return value

    def suites(self) -> list[dict]:
        return self._rows("/api/eval-sets")

    def tasks(self, suite: str) -> list[dict]:
        return self._rows(f"/api/eval-sets/{_path_segment(suite, '评测集')}/tasks")

    def versions(self) -> list[dict]:
        return self._rows("/api/versions?limit=1000")

    def register_version(self, label: str, engine: str, *, commit_sha: str | None = None) -> dict:
        if engine not in ENGINES:
            raise EvalPlatformError("请选择平台支持的 OpenCode 或 Claude Code 引擎。")
        data = {"label": _required_text(label, "版本标签"), "engine": engine}
        if commit_sha is not None:
            data["commit_sha"] = _required_text(commit_sha, "提交哈希")
        return self._object("/api/versions", payload=data)

    def upload_binary(self, version: str, path: Path) -> dict:
        ref = _path_segment(version, "版本")
        if not path.is_file():
            raise EvalPlatformError("请指定要上传的二进制文件。")
        with path.open("rb") as file:
            name = quote(path.name)
            headers = {"Content-Type": "application/octet-stream", "Content-Length": str(os.fstat(file.fileno()).st_size),
                       "Content-Disposition": f'attachment; filename="{name}"; filename*=UTF-8\'\'{name}'}
            return self._object(f"/api/versions/{ref}/artifacts", file=file, headers=headers)

    @staticmethod
    def submission(data: dict) -> dict:
        if data.keys() - {"eval_set", "version", "model", "agent_engine", "variant", "repeats", "tasks", "label",
                          "start_judge"}:
            raise EvalPlatformError("评测提交包含未知字段。")
        payload = {key: _required_text(data.get(key), label) for key, label in
                   (("eval_set", "评测集"), ("version", "版本"), ("model", "平台模型 ID"), ("agent_engine", "执行引擎"))}
        if payload["agent_engine"] not in ENGINES:
            raise EvalPlatformError("请选择 OpenCode 或 Claude Code 执行引擎。")
        for key, label in (("variant", "变体"), ("label", "运行标签")):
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
        payload = self.submission(data)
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
        return self._rows("/api/runs?" + urlencode(query))

    def run(self, evaluation_id: int) -> dict:
        return self._object(f"/api/runs/{_evaluation_id(evaluation_id)}")

    def attempts(self, evaluation_id: int) -> list[dict]:
        return self._rows(f"/api/runs/{_evaluation_id(evaluation_id)}/attempts")

    def events(self, evaluation_id: int) -> list[dict]:
        return self._rows(f"/api/runs/{_evaluation_id(evaluation_id)}/events?limit=50")
