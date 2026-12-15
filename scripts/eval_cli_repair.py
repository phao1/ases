#!/usr/bin/env python3
"""Eval 控制机专用。默认只读。核对脚本、后端实例和文件后，授权管理员可加 --apply 补齐缺失项。

在 Web 数据目录的上级运行 python3 eval_cli_repair.py --data-dir ./data
仅访问本机执行侧 API，不调用提交、判题或删除接口。凭据仅在控制机输入。
"""

import argparse
import base64
import getpass
import hashlib
import http.client
import json
import os
import re
import sys
from pathlib import Path

# The local portal fills only these validated (web ID, bytes, SHA-256) tuples.
PACKAGES = ()


def check_file(path, size, digest):
    if path.is_symlink() or not path.is_file() or path.stat().st_size != size:
        return False
    result = hashlib.sha256()
    with path.open("rb") as stream:
        if stream.read(4) != b"\x7fELF":
            return False
        stream.seek(0)
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            result.update(block)
    return result.hexdigest() == digest


def upload(path, size, digest):
    # Stream a single JSON body. Never put a program or the credential on a command line.
    prefix = b'{"kind":"cli_package","filename":"opencode","encoding":"base64","mime":"application/octet-stream","content":"'
    suffix = b'"}'

    def chunks():
        yield prefix
        result = hashlib.sha256()
        with path.open("rb") as stream:
            for block in iter(lambda: stream.read(3 * 256 * 1024), b""):
                result.update(block)
                yield base64.b64encode(block)
        if result.hexdigest() != digest:
            raise ValueError("上传时源文件发生变化，已中断")
        yield suffix

    return chunks(), len(prefix) + 4 * ((size + 2) // 3) + len(suffix)


class Backend:
    def __init__(self, key):
        self.headers = {"X-API-Key": key, "Accept-Encoding": "identity"}

    def request(self, path, *, body=None, download=None, allow_missing=False):
        # A fixed loopback connection does not follow redirects or inherit proxy settings.
        conn = http.client.HTTPConnection("127.0.0.1", 8080, timeout=180)
        headers = dict(self.headers)
        data = None
        if body is not None:
            data, length = body
            headers.update({"Content-Type": "application/json", "Content-Length": str(length)})
        try:
            conn.request("POST" if body else "GET", "/api/v1/" + path, body=data, headers=headers)
            response = conn.getresponse()
            if allow_missing and response.status == 404:
                return None
            if response.status not in ((200, 201, 204) if body else (200,)):
                raise ValueError(f"{path} 返回 HTTP {response.status}，请核对后端实例、权限及服务日志")
            if body:
                return
            if download:
                remaining, digest = download
                result = hashlib.sha256()
                while block := response.read(min(1024 * 1024, remaining + 1)):
                    remaining -= len(block)
                    if remaining < 0:
                        raise ValueError("下载文件过大")
                    result.update(block)
                if remaining or result.hexdigest() != digest:
                    raise ValueError("下载文件与原程序的大小或 SHA-256 不一致")
                return
            rows = json.loads(response.read(4 * 1024 * 1024))
            if isinstance(rows, dict):
                rows = rows.get("items", rows.get("artifacts", rows.get("data")))
            if not isinstance(rows, list) or not all(isinstance(row, dict) and row.get("kind") for row in rows):
                raise ValueError("无法识别执行侧清单，未继续")
            return rows
        finally:
            conn.close()


def inspect(backend, label, size, digest):
    rows = backend.request(f"versions/{label}/artifacts", allow_missing=True)
    if rows is None:
        return "版本清单 404"
    current = [r for r in rows if r["kind"] == "cli_package"
               and str(r.get("historical", False)).lower() not in ("1", "true")]
    if not current:
        return "缺少 cli_package"
    if len(current) != 1:
        raise ValueError(f"{label} 当前 cli_package 不唯一，禁止覆盖")
    item = current[0]
    ident = str(item.get("artifact_id") or item.get("id"))
    if (not re.fullmatch(r"[1-9][0-9]*", ident) or item.get("sha256") not in (None, digest)
            or item.get("bytes", item.get("size")) not in (None, size)
            or item.get("version_label") not in (None, label)):
        raise ValueError(f"{label} 已有产物无法核实或与原文件冲突，禁止覆盖")
    backend.request(f"artifacts/{ident}/download", download=(size, digest))
    print(f"{label}  已下载核验 cli_package  {size} 字节  SHA-256 {digest}")
    return "verified"


def repair(backend, directory, packages, apply=False):
    pending = []
    for ref, size, digest in packages:
        label = "ases-" + digest[:12]
        folder = directory / str(ref)
        if folder.is_symlink() or not folder.is_dir():
            raise ValueError(f"找不到 Web 版本目录 {folder}，请检查 --data-dir")
        files = [p for p in folder.iterdir() if check_file(p, size, digest)]
        if not files:
            raise ValueError(f"{folder} 中没有与 {label} 完整哈希匹配的 ELF")
        status = inspect(backend, label, size, digest)
        if status != "verified":
            print(f"{label}  Web 文件核验通过  执行侧{status}")
            pending.append((label, files[0], size, digest))
    if pending and not apply:
        print("只读检查结束。请确认此后端与提交服务使用的实例一致，获得授权后再用 --apply 补齐。")
        return 2
    for label, path, size, digest in pending:
        status = inspect(backend, label, size, digest)
        if status == "版本清单 404":
            data = json.dumps({"label": label}).encode()
            backend.request("versions", body=(data, len(data)))
            status = inspect(backend, label, size, digest)
        if status == "缺少 cli_package":
            backend.request(f"versions/{label}/artifacts", body=upload(path, size, digest))
            status = inspect(backend, label, size, digest)
        if status != "verified":
            raise ValueError(f"{label} 仍未通过下载核验，请检查后端日志")
    print("两组执行侧下载核验通过。未提交评测。")
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=Path("data"))
    parser.add_argument("--apply", action="store_true", help="授权管理员补建缺少的版本并补传缺少的执行程序")
    args = parser.parse_args()
    if len(PACKAGES) != 2:
        parser.error("请在门户的原单题联调页面下载已填入两份文件校验值的脚本。")
    key = os.environ.get("ASES_REPAIR_API_KEY")
    if not key:
        if not sys.stdin.isatty():
            parser.error("请在控制机交互终端运行或由授权环境提供凭据。")
        key = getpass.getpass("执行侧 API 凭据（仅限本机，不回显） ")
    if not key or not key.isascii() or not key.isprintable():
        parser.error("本机凭据无效")
    try:
        return repair(Backend(key), args.data_dir, PACKAGES, args.apply)
    except ValueError as error:
        print(f"停止。{error}", file=sys.stderr)
    except (OSError, http.client.HTTPException) as error:
        print(f"停止。{type(error).__name__}。请只读复查两组状态。", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
