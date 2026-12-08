"""List, initialize, and probe model profiles through a temporary gateway."""

import argparse
import json
import math
import os
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from threading import Thread
from typing import Literal

from ases import config, platform, tokens
from ases.gateway.chat import estimate_prompt, json_object, response_usage, sse_objects, usable_usage
from ases.gateway.client import BudgetExhausted, ContextOverflow, LLMError, ProxyClient
from ases.gateway.proxy import make_server
from ases.ledger import Ledger
from ases.models import LOCAL_MODELS, ModelProfile, load_profiles, select_profile
from ases.privacy import SecretRedactor

_MESSAGES = [{"role": "user", "content": "请简短回复 OK。"}]
_TOOL = {"type": "function", "function": {
    "name": "ases_probe", "description": "Check function calling",
    "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
}}
_NEEDLE = "ASES-7419"
_FILLER = "red oak sand dark elm cold ash pond yew reed moss fir birch lake "
_GLYPHS = {"pass": "✓", "fail": "✗", "warning": "!"}


@dataclass(frozen=True)
class Check:
    name: str
    status: Literal["pass", "fail", "warning"]
    message: str
    required: bool = False
    tokens_sent: int | None = None
    reported_prompt_tokens: int | None = None


def register(subparsers: argparse._SubParsersAction) -> None:
    models = subparsers.add_parser("models", help="manage and test model profiles")
    models.add_argument("--models-file", type=Path)
    commands = models.add_subparsers(dest="models_command", required=True)
    listing = commands.add_parser("list", help="list configured models")
    listing.add_argument("--models-file", type=Path, default=argparse.SUPPRESS)
    listing.set_defaults(handler=_list)
    test = commands.add_parser("test", help="test an endpoint through the local gateway")
    test.add_argument("--models-file", type=Path, default=argparse.SUPPRESS)
    test.add_argument("name", metavar="NAME")
    test.add_argument("--full", action="store_true")
    test.add_argument("--json", action="store_true")
    test.set_defaults(handler=_test)
    init = commands.add_parser("init", help="initialize the ignored models.local.json file")
    init.add_argument("--name")
    init.add_argument("--base-url")
    init.add_argument("--model")
    init.add_argument("--window", type=int)
    init.add_argument("--api-key-env")
    init.add_argument("--force", action="store_true")
    init.set_defaults(handler=_init)


def _list(args: argparse.Namespace) -> None:
    for profile in load_profiles(args.models_file).values():
        try:
            key = profile.read_key()
        except ValueError:
            key = None
        redact = SecretRedactor(key, base_url=profile.base_url, header_values=profile.headers().values())
        pricing = (f"${profile.price_cache_hit:g}/${profile.price_input:g}/${profile.price_output:g} per 1M"
                   if profile.has_price else "free")
        print(redact.text(f"{profile.name}\t{profile.label or profile.name}\t{profile.model}\t"
                          f"{profile.context_window}\t{pricing}\tkey={'yes' if key else 'no'}"))


def _init(args: argparse.Namespace) -> None:
    path = config.REPO_ROOT / LOCAL_MODELS
    if not args.force and (path.exists() or path.is_symlink()):
        raise ValueError("models.local.json 已存在。使用 --force 覆盖。")
    interactive = any(value is None for value in (args.name, args.base_url, args.model, args.window))
    try:
        name = args.name if args.name is not None else input("配置名称？ ").strip()
        base_url = args.base_url if args.base_url is not None else input("模型接口地址？ ").strip()
        model = args.model if args.model is not None else input("上游模型 ID？ ").strip()
        window = args.window if args.window is not None else int(input("上下文窗口令牌数？ ").strip())
        key_env = args.api_key_env
        if key_env is None and interactive:
            key_env = input("密钥环境变量名？无需密钥时留空。 ").strip() or None
    except (EOFError, ValueError):
        raise ValueError("请提供配置名称、接口地址、模型 ID 和整数窗口大小。") from None
    if name == "deepseek-flash":
        raise ValueError("deepseek-flash 是内置配置名称。请选择其他名称。")
    profile = ModelProfile(name, base_url, model, window, api_key_env=key_env)
    values = {"base_url": profile.base_url, "model": profile.model, "context_window": profile.context_window}
    values["min_output"] = min(8192, max(1, profile.context_window // 4))
    if profile.api_key_env:
        values["api_key_env"] = profile.api_key_env
    payload = json.dumps({"default": name, "profiles": {name: values}}, ensure_ascii=False, indent=2) + "\n"
    try:
        if args.force:
            platform.atomic_write_text(path, payload)
        else:
            with TemporaryDirectory(dir=path.parent) as directory:
                with NamedTemporaryFile("w", encoding="utf-8", newline="\n", dir=directory, delete=False) as file:
                    file.write(payload)
                staged = Path(file.name)
                if platform.WINDOWS:
                    staged.rename(path)
                else:
                    os.link(staged, path)
    except FileExistsError:
        raise ValueError("models.local.json 已存在。使用 --force 覆盖。") from None
    except OSError:
        raise ValueError("无法写入 models.local.json。请检查目录权限。") from None
    print("已创建 models.local.json。")


def _probe[T](call: Callable[[], T]) -> T | None:
    try:
        return call()
    except (LLMError, ContextOverflow, BudgetExhausted, OSError, ValueError):
        return None


def _long_context(profile: ModelProfile, llm: ProxyClient, ledger: Ledger, percent: int, output: int) -> Check:
    target = profile.context_window * percent // 100
    before = f"请记住记录中的验证码 {_NEEDLE}。 以下是无关记录。 "
    after = " 记录里的验证码是什么？只回复验证码。"
    messages = [{"role": "user", "content": before + after}]
    if estimate_prompt({"messages": messages}) > target:
        return Check(f"long_context_{percent}", "warning", f"{percent}% 长上下文无法测试。请提高窗口上限。", tokens_sent=0)

    # Find the longest ASCII padding that fits the target under the same estimator as the gateway.
    size = math.ceil(target * tokens.CHARS_PER_TOKEN)
    filler = _FILLER * (size // len(_FILLER) + 1)
    low, high = 0, size
    while low < high:
        mid = (low + high + 1) // 2
        messages[0]["content"] = before + filler[:mid] + after
        if estimate_prompt({"messages": messages}) <= target:
            low = mid
        else:
            high = mid - 1
    messages[0]["content"] = before + filler[:low] + after
    sent = estimate_prompt({"messages": messages})
    run_id = f"model-long-{percent}"
    reply = _probe(lambda: llm.chat(messages, run_id=run_id, window=profile.context_window, max_tokens=output))
    observed = reply.usage["prompt_tokens"] if reply is not None and usable_usage(reply.usage) else None
    if observed is None:
        measured = [entry["prompt_tokens"] for entry in ledger.entries(run_id)
                    if entry.get("prompt_tokens") and not entry.get("unmetered")]
        observed = measured[-1] if measured else None
    amount = f"{percent}% 长上下文发送 {sent} 个输入令牌（本地估算）"
    if observed is not None:
        amount += f"，服务端报告 {observed} 个"
    ok = reply is not None and _NEEDLE in reply.text
    message = f"{amount}，找到了验证码。" if ok else f"{amount}，未返回验证码。请检查窗口、用量和输出上限。"
    return Check(f"long_context_{percent}", "pass" if ok else "warning", message, tokens_sent=sent,
                 reported_prompt_tokens=observed)


_STATUS_HINTS = {
    400: "服务不接受请求参数（400）。可用 drop_params 去掉它不支持的参数。",
    401: "密钥不对或没填（401）。请检查 api_key_env 指向的环境变量。",
    403: "没有权限（403）。请检查密钥能否使用这个模型。",
    404: "地址或模型 ID 不对（404）。base_url 通常以 /v1 结尾。",
    429: "被限流（429）。请稍后再试，或降低 max_concurrency。",
    502: "连不上服务。请检查 base_url、网络和证书。",
}


def _failure(ledger: Ledger, run_id: str) -> str:
    entries = ledger.entries(run_id)
    status = entries[-1]["status"] if entries else 502
    if entries and entries[-1].get("reply_truncated"):
        return "回答被截断。请调大 min_output，或关闭思考。"
    if 200 <= status < 300:
        return "服务有响应，但没有返回可用的回答。"
    return _STATUS_HINTS.get(status, f"服务返回状态码 {status}。")


def _checks(profile: ModelProfile, llm: ProxyClient, ledger: Ledger, *, full: bool) -> list[Check]:
    window = profile.context_window
    output = min(2048, max(1, window // 20))  # Leave room for a reasoning model's thinking.
    reply = _probe(lambda: llm.chat(_MESSAGES, run_id="model-short", window=window, max_tokens=output))
    completion = bool(reply and reply.text.strip())
    measured = any(200 <= entry["status"] < 300 and not entry.get("unmetered")
                   for entry in ledger.entries("model-short"))
    checks = [
        Check("completion", "pass" if completion else "fail", "短回复可用。" if completion
              else f"短回复失败。{_failure(ledger, 'model-short')}", required=True),
        Check("usage", "pass" if measured else "warning", "返回了输入和输出的 token 用量。" if measured
              else "短回复缺少完整用量。请在服务端启用 usage，网关会估算缺失数据。"),
    ]
    json_messages = [{"role": "user", "content": '请回复一个 JSON 对象，例如 {"ok":true}。'}]
    reply = _probe(lambda: llm.chat(json_messages, run_id="model-json", window=window, max_tokens=output, json_mode=True))
    dropped = ("response_format" in profile.drop_params
               or any(entry.get("response_format_dropped") for entry in ledger.entries("model-json")))
    json_ok = reply is not None and isinstance(_probe(lambda: json.loads(reply.text)), dict) and not dropped
    checks.append(Check("json_mode", "pass" if json_ok else "warning", "JSON 模式可用。" if json_ok
                        else "JSON 模式未验证。请检查 response_format 支持，或用 drop_params 关闭它。"))

    tool = _probe(lambda: llm.request({
        "messages": [{"role": "user", "content": "请调用 ases_probe 工具，无需文字回复。"}],
        "max_tokens": output, "tools": [_TOOL], "stream": False,
    }, run_id="model-tool", window=window))
    choices = json_object(tool or b"").get("choices") or []
    message = choices[0].get("message") if isinstance(choices, list) and choices and isinstance(choices[0], dict) else None
    calls = message.get("tool_calls") if isinstance(message, dict) else []
    tool_ok = isinstance(calls, list) and any(
        isinstance(call, dict) and isinstance(function := call.get("function"), dict) and function.get("name") == "ases_probe"
        for call in calls
    )
    checks.append(Check("tool_calling", "pass" if tool_ok else "fail", "工具调用可用，满足 Pi 的接口要求。" if tool_ok
                        else "模型未返回工具调用。请启用函数调用，或换用支持工具调用的模型。", required=True))

    stream = _probe(lambda: llm.request({"messages": _MESSAGES, "max_tokens": output, "stream": True},
                                        run_id="model-stream", window=window))
    streamed = bool(stream and any(event.get("choices") for event in sse_objects(stream)))
    stream_usage = streamed and usable_usage(response_usage(stream))
    if stream_usage:
        checks.append(Check("streaming", "pass", "流式回复也带有 token 用量。"))
    elif streamed:
        checks.append(Check("streaming", "warning", "SSE 缺少用量。请启用 stream_options.include_usage。"))
    else:
        checks.append(Check("streaming", "fail", "未收到 SSE 流式回复。请检查接口是否支持 stream。"))
    if full:
        checks.extend(_long_context(profile, llm, ledger, percent, output) for percent in (50, 90))
    return checks


def _unavailable(hint: str, *, full: bool) -> list[Check]:
    checks = [
        Check("completion", "fail", f"未检查短回复。{hint}", required=True),
        Check("usage", "warning", f"未检查用量。{hint}"),
        Check("json_mode", "warning", f"未检查 JSON 模式。{hint}"),
        Check("tool_calling", "fail", f"未检查工具调用。{hint}", required=True),
        Check("streaming", "warning", f"未检查流式回复。{hint}"),
    ]
    if full:
        checks.extend(Check(f"long_context_{n}", "warning", f"未检查 {n}% 长上下文。{hint}", tokens_sent=0)
                      for n in (50, 90))
    return checks


def _diagnose(profile: ModelProfile, key: str | None, *, full: bool,
              upstream_base_url: str | None = None) -> list[Check]:
    with TemporaryDirectory(prefix="ases-model-test-") as temp:
        ledger = Ledger(Path(temp) / "ledger.jsonl")
        with make_server(0, key, ledger, math.inf, profile=profile, upstream_base_url=upstream_base_url) as server:
            thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
            thread.start()
            try:
                llm = ProxyClient(profile.model, port=server.server_port, timeout_s=profile.client_timeout_s)
                return _checks(profile, llm, ledger, full=full)
            finally:
                server.shutdown()
                thread.join()


def test_profile(profile: ModelProfile, key: str | None, *, full: bool = False,
                 upstream_base_url: str | None = None) -> list[Check]:
    if profile.needs_key and not key:
        return _unavailable("请配置模型所需的密钥。", full=full)
    try:
        return _diagnose(profile, key, full=full, upstream_base_url=upstream_base_url)
    except (OSError, ValueError):
        return _unavailable("无法启动网关。请检查 CA 文件和本地监听权限。", full=full)


def check_lines(checks: list[Check]) -> list[str]:
    return [f"{_GLYPHS[check.status]} {check.message}" for check in checks]


def _test(args: argparse.Namespace) -> int:
    profile = select_profile(args.models_file, args.name)
    key = _probe(profile.read_key)
    checks = test_profile(profile, key, full=args.full)
    ok = all(check.status == "pass" for check in checks if check.required)
    redact = SecretRedactor(key, base_url=profile.base_url, header_values=profile.headers().values())
    if args.json:
        print(json.dumps({"name": redact.text(profile.name), "ok": ok,
                          "checks": [asdict(check) for check in checks]}, ensure_ascii=False))
    else:
        for line in check_lines(checks):
            print(line)
    return 0 if ok else 1
