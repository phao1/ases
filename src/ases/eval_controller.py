"""Opt-in controller verification for a single configured Eval Web endpoint."""

from __future__ import annotations

import json
import os
import re
import subprocess
from collections.abc import Sequence

from ases.eval_platform import EvalPlatformError, platform_url

Manifest = tuple[int, int, str]
_COMMAND = "python3 -I ~/.local/share/ases-eval/eval_cli_repair.py --stdio --apply"
_ERRORS = {
    "setup": "请确认控制机已安装脚本，并检查 Web 数据目录与执行侧凭据配置。",
    "file": "Web 版本目录内没有匹配的 ELF 文件。请核对数据目录、版本号、字节数与 SHA-256。",
    "backend": "控制机无法访问本机执行侧接口，请检查 8080 服务、权限和存储。",
    "verify": "执行侧清单、文件或下载校验不符。请核对版本和现有 cli_package，未覆盖已有程序。",
}


def configured(endpoint: str) -> bool:
    """The portal/API request cannot choose an SSH destination or enable repairs."""
    address = os.environ.get("ASES_EVAL_REPAIR_URL", "").strip()
    return bool(address and endpoint == address.rstrip("/") and os.environ.get("ASES_EVAL_REPAIR_SSH", "").strip())


def enabled(endpoint: str) -> bool:
    address = os.environ.get("ASES_EVAL_REPAIR_URL", "").strip()
    host = os.environ.get("ASES_EVAL_REPAIR_SSH", "").strip()
    if not host and not address:
        return False
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}", host) or not address:
        raise EvalPlatformError("请同时设置 ASES_EVAL_REPAIR_URL 和有效的 ASES_EVAL_REPAIR_SSH 主机别名。", status=422)
    if platform_url(address) != address.rstrip("/") or not configured(endpoint):
        raise EvalPlatformError("控制机绑定的 ASES_EVAL_REPAIR_URL 须与当前 Eval 平台根地址一致。", status=422)
    return True


def verify(endpoint: str, packages: Sequence[Manifest]) -> list[str]:
    """A check with an empty manifest probes setup only. Never expose SSH output."""
    if not enabled(endpoint):
        raise EvalPlatformError("未启用自动补包，请配置控制机并重启门户。", status=422)
    manifest = [list(package) for package in packages]
    if (len(manifest) > 2 or any(type(ref) is not int or ref <= 0 or type(size) is not int or size <= 0
                                 or not re.fullmatch(r"[0-9a-f]{64}", digest) for ref, size, digest in manifest)
            or len({p[0] for p in manifest}) != len(manifest)
            or len({p[2][:12] for p in manifest}) != len(manifest)):
        raise EvalPlatformError("自动补包清单中的版本、大小或 SHA-256 无效。", status=422)
    command = ["ssh", "-T", "-oBatchMode=yes", "-oStrictHostKeyChecking=yes", "-oConnectTimeout=12",
               "-oForwardAgent=no", "-oClearAllForwardings=yes", os.environ["ASES_EVAL_REPAIR_SSH"].strip(), _COMMAND]
    request = json.dumps({"packages": manifest}, separators=(",", ":")).encode("ascii")
    try:
        result = subprocess.run(command, input=request, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                timeout=600 if manifest else 25, check=False)
    except subprocess.TimeoutExpired:
        raise EvalPlatformError("控制机核验超时，未提交评测。可按原版本重新核验。", status=422) from None
    except OSError:
        raise EvalPlatformError("无法启动 OpenSSH 客户端，请检查 ssh 安装和权限。", status=422) from None
    if result.returncode == 255:
        raise EvalPlatformError("控制机 SSH 连接失败。请核对主机别名、主机指纹和非交互登录权限。", status=422)
    try:
        reply = json.loads(result.stdout) if len(result.stdout) <= 2048 else None
    except (ValueError, RecursionError):
        reply = None
    if isinstance(reply, dict):
        error = _ERRORS.get(str(reply.get("error")))
        if error:
            raise EvalPlatformError(error, status=422)
        statuses = reply.get("status")
        if (result.returncode == 0 and json.dumps(reply.get("verified")) == json.dumps(manifest)
                and isinstance(statuses, list) and len(statuses) == len(manifest)
                and all(value in ("verified", "repaired") for value in statuses)):
            return statuses
    raise EvalPlatformError("控制机未返回匹配的下载核验结果，请检查脚本安装和版本。未提交评测。", status=422)
