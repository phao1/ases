#!/usr/bin/env python3
"""Eval 控制机专用。默认只读。核对脚本、后端实例和文件后，授权管理员可加 --apply 补齐缺失项。

在 Web 数据目录的上级运行 python3 eval_cli_repair.py --data-dir ./data
仅访问本机执行侧 API，不调用提交、判题或删除接口。凭据仅在控制机输入。
"""

import argparse
import base64
import contextlib
import getpass
import hashlib
import http.client
import json
import os
import re
import stat
import sys
import tempfile
from pathlib import Path

# The local portal fills only these validated (web ID, bytes, SHA-256) tuples.
PACKAGES = ()


class WebFileError(ValueError):
    pass


class BackendError(ValueError):
    pass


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
                raise BackendError(f"{path} 返回 HTTP {response.status}，请核对后端实例、权限及服务日志")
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
                label = path.split("/")[1]
                if any(rows.get(k) not in (None, label) for k in ("label", "version_label")):
                    raise ValueError("执行侧清单的版本标签不匹配")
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


def repair(backend, directory, packages, apply=False, *, repaired=None):
    pending = []
    for ref, size, digest in packages:
        label = "ases-" + digest[:12]
        folder = directory / str(ref)
        if folder.is_symlink() or not folder.is_dir():
            raise WebFileError(f"找不到 Web 版本目录 {folder}，请检查 --data-dir")
        files = [p for p in folder.iterdir() if check_file(p, size, digest)]
        if not files:
            raise WebFileError(f"{folder} 中没有与 {label} 完整哈希匹配的 ELF")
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
            if repaired is not None and status == "verified":
                repaired.add(digest)
        if status != "verified":
            raise ValueError(f"{label} 仍未通过下载核验，请检查后端日志")
    print("两组执行侧下载核验通过。未提交评测。" if len(packages) == 2 else "执行侧下载核验通过。未提交评测。")
    return 0


def _private_write(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        out.write(data)
    os.replace(out.name, path)


def install(directory, save_key):
    """Install the standalone file on the controller. No network or service changes."""
    if PACKAGES or os.name != "posix" or not directory.is_dir():
        raise ValueError("请在 Linux 控制机使用仓库脚本，并指定 Web 版本数据目录。")
    root = Path.home() / ".local/share/ases-eval"
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if root.is_symlink() or root.stat().st_uid != os.getuid() or root.stat().st_mode & 0o077:
        raise ValueError("请将控制机安装目录设为当前用户独有，权限 0700。")
    if save_key:
        if not sys.stdin.isatty():
            raise ValueError("请在交互终端配置凭据。")
        key = getpass.getpass("执行侧 API 凭据（仅保存在控制机，权限 0600） ")
        if not key or not key.isascii() or not key.isprintable():
            raise ValueError("本机凭据无效")
        _private_write(root / "api-key", key.encode("ascii"))
    _private_write(root / "data-dir", str(directory.resolve()).encode("utf-8"))
    _private_write(root / "eval_cli_repair.py", Path(__file__).read_bytes())
    print("已安装控制机补包脚本。请在 ASES 电脑运行 eval check-controller。")
    return 0


def _request(stream):
    data = stream.read(1025)
    if len(data) > 1024:
        raise ValueError("清单过大")
    request = json.loads(data)
    if not isinstance(request, dict) or request.keys() != {"packages"}:
        raise ValueError("仅接受版本清单")
    rows = request["packages"]
    if not isinstance(rows, list) or len(rows) > 2:
        raise ValueError("清单数量无效")
    for row in rows:
        if not isinstance(row, list) or len(row) != 3:
            raise ValueError("清单格式无效")
        ref, size, digest = row
        if (type(ref) is not int or not 0 < ref < 2**63 or type(size) is not int or not 0 < size < 2**63
                or not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest)):
            raise ValueError("版本信息无效")
    if len({r[0] for r in rows}) != len(rows) or len({r[2][:12] for r in rows}) != len(rows):
        raise ValueError("清单版本重复")
    return rows


def _connection(root):
    directory = Path((root / "data-dir").read_text(encoding="utf-8"))
    if not directory.is_absolute() or not directory.is_dir():
        raise ValueError("数据目录不可用")
    key = os.environ.get("ASES_REPAIR_API_KEY")
    if not key:
        path = root / "api-key"
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("本机凭据权限不符合要求")
        key = path.read_text(encoding="ascii").strip()
    if not key or not key.isascii() or not key.isprintable():
        raise ValueError("本机凭据无效")
    return Backend(key), directory


def controller(root, stream):
    """One bounded SSH request. stdout is reserved for a machine-readable receipt."""
    try:
        packages = _request(stream)
        backend, directory = _connection(root)
    except (ValueError, OSError, RecursionError):
        return {"error": "setup"}
    repaired = set()
    if packages:
        import fcntl

        try:
            # Serialize check/create/upload for concurrent jobs from this installation.
            with (root / "data-dir").open("rb") as lock, contextlib.redirect_stdout(sys.stderr):
                fcntl.flock(lock, fcntl.LOCK_EX)
                repair(backend, directory, packages, apply=True, repaired=repaired)
        except WebFileError:
            return {"error": "file"}
        except (BackendError, OSError, http.client.HTTPException):
            return {"error": "backend"}
        except (ValueError, RecursionError):
            return {"error": "verify"}
    return {"verified": packages, "status": ["repaired" if row[2] in repaired else "verified" for row in packages]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=Path("data"))
    parser.add_argument("--apply", action="store_true", help="授权管理员补建缺少的版本并补传缺少的执行程序")
    parser.add_argument("--install", action="store_true", help="安装独立的 SSH 补包脚本")
    parser.add_argument("--save-key", action="store_true", help="安装时在控制机交互输入凭据并保存为 0600 文件")
    parser.add_argument("--stdio", action="store_true", help="从 SSH 标准输入读取本次任务的版本清单")
    args = parser.parse_args()
    if args.install:
        if args.stdio or args.apply:
            parser.error("安装不执行补包")
        try:
            return install(args.data_dir, args.save_key)
        except (ValueError, OSError) as error:
            parser.error(str(error))
    if args.save_key:
        parser.error("--save-key 仅用于 --install")
    if args.stdio:
        if PACKAGES or not args.apply or os.name != "posix":
            parser.error("SSH 补包仅适用于已安装的控制机脚本，请指定 --apply")
        result = controller(Path(__file__).resolve().parent, sys.stdin.buffer)
        print(json.dumps(result))
        return int("error" in result)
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
