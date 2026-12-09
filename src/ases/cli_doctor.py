"""Chinese diagnostics for a local ASES installation."""

import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
from contextlib import ExitStack
from dataclasses import asdict
from pathlib import Path

from ases import config, platform
from ases.agents import windows
from ases.agents.isolation import Isolation, resolve_isolation, work_base
from ases.agents.kernels import KernelUnavailable, add_kernel_args, find_node, kernel_choice, resolve_kernel
from ases.cli_models import Check, _diagnose, _unavailable
from ases.doctor_smoke import scripted_model, smoke
from ases.models import ModelProfile, _local_profiles, _models_path, select_profile


def register(subparsers: argparse._SubParsersAction) -> None:
    doctor = subparsers.add_parser("doctor", help="检查本地安装和模型接口")
    doctor.add_argument("--models-file", type=Path)
    doctor.add_argument("--model-profile", metavar="NAME")
    doctor.add_argument("--smoke", action="store_true", help="运行问答和修改冒烟测试")
    doctor.add_argument("--fake-model", action="store_true", help="用本机模拟模型执行免费冒烟测试")
    doctor.add_argument("--json", action="store_true")
    add_kernel_args(doctor)
    doctor.set_defaults(handler=_run)


def _git_check() -> Check:
    try:
        result = platform.run_git("--version", capture_output=True, encoding="utf-8", errors="replace", timeout=5,
                                  env={"PATH": platform.host_path()})
        if result.returncode == 0 and result.stdout.startswith("git version "):
            return Check("git", "pass", "Git " + result.stdout.removeprefix("git version ").strip())
    except (OSError, subprocess.TimeoutExpired):
        pass
    return Check("git", "fail", "Git 不可用。请安装 Git。")


def _resources() -> list[Check]:
    gib = 1 << 30
    try:
        base = work_base()
        if base.is_relative_to(config.REPO_ROOT.resolve()):
            disk = Check("disk", "fail", "请将 ASES_WORK_DIR 设在 ASES 仓库外。")
        else:
            directory = next(path for path in (base, *base.parents) if path.is_dir())
            free = shutil.disk_usage(directory).free
            disk = Check("disk", "pass" if free >= gib else "warning", f"工作盘剩余 {free / gib:.1f} GiB。")
    except (OSError, RuntimeError, StopIteration):
        disk = Check("disk", "fail", "无法检查工作盘。请检查 ASES_WORK_DIR。")
    try:
        if platform.WINDOWS:
            _, free = platform.windows_memory()
        elif sys.platform == "linux":
            meminfo = Path("/proc/meminfo").read_text(encoding="ascii")
            free = int(next(line.split()[1] for line in meminfo.splitlines() if line.startswith("MemAvailable:"))) * 1024
        else:
            free = os.sysconf("SC_AVPHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")
        if free < 0:
            raise ValueError
        memory = Check("memory", "pass" if free >= gib else "warning", f"可用内存 {free / gib:.1f} GiB。")
    except (AttributeError, OSError, ValueError, StopIteration):
        memory = Check("memory", "warning", "无法读取可用内存。")
    return [disk, memory]


def _ports() -> list[Check]:
    checks = []
    for label, port in (("gateway_port", config.PROXY_PORT), ("portal_port", 8765)):
        try:
            with socket.socket() as listener:
                listener.bind(("127.0.0.1", port))
            checks.append(Check(label, "pass", f"本机端口 {port} 可用。"))
        except (OSError, OverflowError):
            checks.append(Check(label, "fail", f"本机端口 {port} 无法绑定。请检查占用和监听权限。"))
    return checks


def _models(args: argparse.Namespace, checks: list[Check]) -> ModelProfile | None:
    name = args.model_profile or os.environ.get("ASES_MODEL_PROFILE")
    try:
        path = _models_path(args.models_file)
        profiles, default = _local_profiles(path)
        name = name or default
        checks.append(Check("model_file", "pass" if path else "warning",
                            f"模型文件可读取，包含 {len(profiles)} 个自定义配置。" if path
                            else "未配置模型文件。可复制 models.example.json 开始填写。"))
        if name is not None:
            return select_profile(path, name)
    except (ValueError, OSError, RuntimeError):
        checks.append(Check("model_profile" if name and any(c.name == "model_file" for c in checks) else "model_file",
                            "fail", "无法读取模型配置。请检查文件和配置名称。"))
    return None


def _run(args: argparse.Namespace) -> int:
    python_ok = sys.version_info >= (3, 12)
    checks = [Check("python", "pass" if python_ok else "fail",
                    "Python " + sys.version.split()[0] + ("" if python_ok else "，需要 3.12 或更新版本。")), _git_check()]
    kernel = choice = None
    try:
        choice = kernel_choice(args.kernel) or "auto"
        kernel = resolve_kernel(choice)
    except ValueError:
        pass
    try:
        node = find_node()
        checks.append(Check("node", "pass", f"Node.js {node.version}"))
    except KernelUnavailable:
        need_node = kernel is None or kernel.node is not None
        hint = ("下载地址 https://nodejs.org/en/download 。" if platform.WINDOWS
                else "可运行 scripts/setup_source.sh --with-node。")
        checks.append(Check("node", "fail" if need_node else "warning",
                            "需要 Node.js 22.19 或更新版本。" + hint))
    if platform.WINDOWS:
        bash = windows.git_bash()
        needs_bash = choice == "pi" or kernel is not None and kernel.name == "pi"
        checks.append(Check("git_bash", "pass" if bash else "fail" if needs_bash else "warning",
                            "找到 Git Bash。" if bash else
                            "Pi 需要 Git Bash。请安装 Git for Windows，或用 ASES_GIT_BASH 指定 bash.exe。"))
    setup = "scripts/setup_source.ps1" if platform.WINDOWS else "scripts/setup_source.sh"
    opencode_flag = "-WithOpenCode" if platform.WINDOWS else "--with-opencode"
    for name, label, installer in (("pi", "Pi", setup), ("opencode", "OpenCode", f"{setup} {opencode_flag}"),
                                   ("dsh", "DeepSeek Harness", "npm install -g @deepseek-ai/dsh@0.2.2-rc.5")):
        try:
            found = kernel if kernel is not None and kernel.name == name else resolve_kernel(name)
            checks.append(Check(name, "pass", f"{label} {found.version}"))
        except KernelUnavailable:
            checks.append(Check(name, "warning", f"{label} 不可用。可运行 {installer}。"))
    if kernel is None:
        checks.append(Check("kernel", "fail", "所选内核不可用。请检查 Pi、OpenCode 或 DeepSeek Harness 的安装。"))
    isolation = None
    try:
        if kernel is not None and not kernel.local and not args.sandbox_tests:
            isolation = Isolation()
            checks.append(Check("isolation", "pass", "容器内核使用镜像隔离。"))
        else:
            isolation = resolve_isolation(args.isolation, warn=False)
            if isolation.bwrap:
                checks.append(Check("isolation", "pass", "隔离使用 bwrap，网络与宿主机共享。"))
            else:
                checks.append(Check("isolation", "warning", "隔离为 none，命令以当前用户权限运行。"))
    except (OSError, ValueError):
        detail = ("Windows 不支持 bwrap。请使用 --isolation none 或 auto。" if platform.WINDOWS
                  else "隔离设置不可用。请检查 bubblewrap、用户命名空间和 ASES_SANDBOX_RO。")
        checks.append(Check("isolation", "fail", detail))
    checks.extend(_resources())
    selected = _models(args, checks)
    checks.extend(_ports())
    with ExitStack() as stack:
        profile = selected
        key = None
        if args.fake_model:
            try:
                profile = stack.enter_context(scripted_model())
            except OSError:
                profile = None
                checks.append(Check("fake_model", "fail", "无法启动本机模拟模型。请检查监听权限。"))
        elif profile is not None:
            try:
                key = profile.read_key()
            except ValueError:
                pass
        if selected is not None and profile is not None:
            if profile.needs_key and not key:
                checks.extend(_unavailable("请配置模型所需的密钥。", full=False))
            else:
                try:
                    checks.extend(_diagnose(profile, key, full=False))
                except (OSError, ValueError):
                    checks.extend(_unavailable("请检查 CA 文件和本机监听权限。", full=False))
        if args.smoke or args.fake_model:
            if profile is None or kernel is None or isolation is None or (profile.needs_key and not key):
                checks.append(Check("smoke", "fail", "冒烟未运行。请检查内核、隔离和模型，或使用 --fake-model。"))
            else:
                if args.fake_model:
                    checks.append(Check("fake_model", "pass", "冒烟使用本机模拟模型，费用为零。"))
                try:
                    checks.extend(Check(*check) for check in smoke(kernel, isolation, profile, key,
                                                                   sandbox_tests=args.sandbox_tests))
                except (OSError, RuntimeError, ValueError):
                    checks.append(Check("smoke", "fail", "冒烟启动失败。请检查工作目录权限、本机监听和模型设置。"))
    ok = all(check.status != "fail" for check in checks)
    if args.json:
        print(json.dumps({"ok": ok, "kernel": kernel.name if kernel else None,
                          "kernel_version": kernel.version if kernel else None,
                          "isolation": isolation.mode if isolation is not None else None,
                          "checks": [asdict(check) for check in checks]}, ensure_ascii=False))
    else:
        glyphs = {"pass": "✓", "warning": "!", "fail": "✗"}
        for check in checks:
            print(f"{glyphs[check.status]} {check.message}")
    return 0 if ok else 1
