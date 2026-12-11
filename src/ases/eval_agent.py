"""ASES as a single-task executable for an OpenCode-style evaluation runner."""

import argparse
import json
import os
import pkgutil
import re
import signal
import sys
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit
from uuid import uuid4

from ases import __version__, abilities, cli_eval, config, platform
from ases.bench.schema import Task
from ases.cli_solve import solve_workspace
from ases.core.bash import run_bash
from ases.core.orchestrator import EditOptions, PromptOverflow
from ases.core.protocol import Action
from ases.eval_stream import EvalStream
from ases.eval_tools import EvalToolClient, ToolExchange, prompt_window, tools_for
from ases.eval_transport import attempt_transport
from ases.gateway.client import BudgetExhausted
from ases.ledger import Ledger, summarize
from ases.models import ModelProfile, completion_base_url
from ases.privacy import SecretRedactor

MAX_STEPS = 200
MAX_CALLS = 800
_PLACEHOLDERS = {"empty", "none", "null", "dummy", "placeholder", "no-key", "not-needed", "not-required",
                 "dummy-api-key", "test-api-key", "not-a-real-key", "no-api-key-required",
                 "your-api-key", "your-api-key-here", "your-api-key-goes-here", "your-openai-api-key", "<api-key>",
                 "sk-your-api-key", "sk-placeholder", "sk-dummy", "sk-not-needed", "sk-no-key-required"}


def _object(value: object, field: str) -> dict:
    if not isinstance(value, dict):
        raise ValueError(f"Expected a JSON object for {field}")
    return value


def _setting(value: object, field: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"Expected a string for {field}")
    if match := re.fullmatch(r"\{env:([A-Za-z_][A-Za-z0-9_]*)\}", value):
        if not (value := os.environ.get(match[1])):
            raise ValueError(f"Missing environment variable for {field}")
    return value


@dataclass(frozen=True)
class _AttemptModel:
    profile: ModelProfile
    route: str
    key: str | None = field(repr=False)
    anthropic: bool = False


def _model(route: str | None, *, opencode_alias: bool = False) -> _AttemptModel:
    filename = os.environ.get("OPENCODE_CONFIG")
    path = Path(filename).resolve() if filename else None
    route = route or os.environ.get("ANTHROPIC_MODEL")
    openai_base, anthropic_base = os.environ.get("OPENAI_BASE_URL"), os.environ.get("ANTHROPIC_BASE_URL")
    injected = openai_base or anthropic_base
    raw = os.environ.get("OPENCODE_CONFIG_CONTENT")
    try:
        if raw is None and path is not None:
            raw = path.read_text(encoding="utf-8")
        cfg = _object(json.loads(raw) if raw is not None else {}, "OpenCode config")
    except (OSError, ValueError):
        if not (injected and route):
            raise
        cfg = {}
    route = route or cfg.get("model") or os.environ.get("ASES_MODEL")
    if not isinstance(route, str) or not route.strip():
        raise ValueError("Supply a model with --model provider/model")
    provider, sep, model = route.partition("/")
    if not sep:
        model, provider = provider, ""
    providers = cfg.get("provider", {})
    upstream_model = model if model and (provider == "myai" or isinstance(providers, dict) and provider in providers) else route
    if injected:
        anthropic = not openai_base
        key = os.environ.get("ANTHROPIC_AUTH_TOKEN" if anthropic else "OPENAI_API_KEY")
        profile = ModelProfile("eval", completion_base_url(injected), upstream_model, config.SMALL_WINDOW, _source=path)
        return _AttemptModel(profile, route, key, anthropic)
    providers = _object(providers, "provider")
    settings = _object(providers.get(provider, {}), "selected provider")
    options = _object(settings.get("options", {}), "provider options")
    models = _object(settings.get("models", {}), "provider models")
    definition = _object(models.get(model, {}), "model")
    limits = _object(definition.get("limit", {}), "model limit")
    base = options.get("baseURL") or os.environ.get("ASES_UPSTREAM_BASE_URL")
    if not base:
        raise ValueError("Supply OPENAI_BASE_URL, ANTHROPIC_BASE_URL or provider.options.baseURL")
    context = limits.get("context", config.SMALL_WINDOW)
    if opencode_alias:
        upstream_model = definition.get("id", upstream_model)
    profile = ModelProfile("eval", completion_base_url(_setting(base, "baseURL")), upstream_model,
                           context, _source=path)
    key = os.environ.get("OPENAI_API_KEY") or _setting(options.get("apiKey", ""), "apiKey")
    return _AttemptModel(profile, route, key or None)


def _attempt_secrets(*values: str | None) -> tuple[str, ...]:
    return tuple(value for value in values
                 if value and len(value) >= 12 and value.strip("/ ").casefold().replace("_", "-") not in _PLACEHOLDERS)


def _package_abilities() -> tuple[str, ...]:
    try:
        raw = pkgutil.get_data(__package__, abilities.CONFIG_FILE)
    except FileNotFoundError:
        return abilities.ALL
    except OSError as exc:
        if exc.errno == 0:  # zipimport uses errno 0 for an absent entry
            return abilities.ALL
        raise ValueError("无法读取打包的能力设置。请重新打包 ASES。") from None
    if raw is None:
        return abilities.ALL
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        raise ValueError("打包的能力设置格式有误。请重新打包 ASES。") from None
    if not isinstance(data, dict) or data.keys() != {"abilities"} or not isinstance(data["abilities"], list):
        raise ValueError("打包的能力设置格式有误。请重新打包 ASES。")
    return abilities.validate(data["abilities"])


class _Output:
    def __init__(self, json_lines: bool) -> None:
        self.json_lines = json_lines
        self.session = "ses_" + uuid4().hex
        self.message = "msg_" + uuid4().hex
        self.redact = SecretRedactor(None)

    def event(self, kind: str, **fields: object) -> None:
        data = {"type": kind, "timestamp": time.time_ns() // 1_000_000, "sessionID": self.session, **fields}
        print(json.dumps(self.redact.json(data), ensure_ascii=False), flush=True)

    def part(self, kind: str, **fields: object) -> None:
        if self.json_lines:
            self.event(kind.replace("-", "_"), part={"type": kind, "id": "prt_" + uuid4().hex,
                       "sessionID": self.session, "messageID": self.message, **fields})
        elif kind == "text":
            print(fields["text"], flush=True)

    def start(self, cwd: Path, model: str) -> None:
        self.part("step-start")

    def finish(self, text: str, totals: dict, *, ases: dict, error: bool = False, subtype: str | None = None) -> None:
        if error:
            if self.json_lines:
                self.event("error", error={"name": "UnknownError", "data": {"message": text}})
            return
        self.part("text", text=text)
        self.part("step-finish", reason="stop", cost=totals.get("cost_usd", 0),
                  tokens={"input": totals.get("cache_miss", 0), "output": totals.get("completion_tokens", 0),
                          "reasoning": 0, "cache": {"read": totals.get("cache_hit", 0), "write": 0}})


class _AttemptTerminated(BaseException):
    pass


class _MaxTurns(RuntimeError):
    pass


def _terminate(signum: int, frame: object) -> None:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    raise _AttemptTerminated("Attempt stopped by SIGTERM")


def _stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        if reconfigure := getattr(stream, "reconfigure", None):
            reconfigure(encoding="utf-8", errors="backslashreplace")


def _run(args: argparse.Namespace) -> int:
    _stdio()
    run_id = f"C-eval-{uuid4().hex}-r0"
    exchange = ToolExchange(run_id)
    stream = EvalStream(exchange) if args.format == "stream-json" else None
    output = stream or _Output(args.format == "json")
    injected_secrets = _attempt_secrets(os.environ.get("OPENAI_API_KEY"), os.environ.get("ANTHROPIC_AUTH_TOKEN"))
    output.redact = SecretRedactor(None, secrets=injected_secrets)
    usage = {}
    calls = {"main": 0, "expert": 0, "consult": 0}
    telemetry = {"abilities": [], "regions": None, "calls": calls, "splits": 0}

    def regions(count: int) -> None:
        telemetry["regions"] = count

    def split() -> None:
        telemetry["splits"] += 1

    terminated = False
    previous = signal.signal(signal.SIGTERM, _terminate) if threading.current_thread() is threading.main_thread() else None
    try:
        selected = _package_abilities()
        telemetry["abilities"] = list(selected)
        exchange.tools = tools_for(selected)
        workdir = args.dir.resolve()
        if not workdir.is_dir():
            raise ValueError("Task workdir must be a directory")
        prompt = " ".join(args.prompt)
        if not prompt and not sys.stdin.isatty():
            prompt = sys.stdin.read()
        if not prompt.strip():
            raise ValueError("Supply a task prompt as an argument or on stdin")
        selection = _model(args.model, opencode_alias=args.format == "json")
        profile, key = selection.profile, selection.key
        prefix = urlsplit(profile.base_url).path.removesuffix("/v1").rstrip("/")
        secrets = (*injected_secrets, *_attempt_secrets(key, prefix))
        redact = output.redact = SecretRedactor(None, base_url=profile.base_url, secrets=secrets)
        task = Task(output.session, "U1", 0, 0, redact.text(prompt))

        def activity(event: dict) -> None:
            if event["type"] == "activity":
                print(redact.text(f"{event['kind']} {event['detail']}")[:300], file=sys.stderr, flush=True)

        def on_action(action: Action, result: str | None) -> None:
            if stream is not None:
                stream.action(action, None if result is None else result + exchange.notice)
            if result is not None:
                exchange.observed(redact.text(result))

        output.start(workdir, selection.route)
        window = prompt_window(profile.context_window, exchange.tools)
        if window <= 0:
            raise PromptOverflow("Model context window is too small for the 16384-token output allowance and tools")
        bash = partial(run_bash, private_values=tuple(value for value in (key, profile.base_url) if value),
                       redact=redact.text)
        names = {action: name for name, action in exchange.actions.items()} if selected != abilities.ALL else None
        edit = EditOptions(tool_mode=True, bash=bash, defer_index=True, show_map="map" in selected,
                           tool_names=names, on_split=split)
        with TemporaryDirectory(prefix="ases-eval-") as temp:
            state_dir = Path(temp)
            ledger = Ledger(state_dir / "ledger.jsonl")
            ledger.set_run_caps(run_id, (MAX_CALLS, None))
            try:
                result = solve_workspace(task, workdir, state_dir, window=window,
                                         techniques=abilities.techniques(selected), multi_agent="experts" in selected,
                                         max_steps=MAX_STEPS, max_calls=MAX_CALLS, profile=profile, key=key, redact=redact,
                                         ledger=ledger, run_id=run_id, emit=activity,
                                         upstream=attempt_transport(profile, anthropic=selection.anthropic,
                                                                    original_model=selection.route, max_calls=MAX_CALLS),
                                         client_factory=partial(EvalToolClient, exchange=exchange,
                                                                context_window=profile.context_window),
                                         on_action=on_action, edit_options=edit,
                                         on_region_count=regions if "map" in selected else None,
                                         reply_redactor=SecretRedactor(None, secrets=secrets))
            finally:
                try:
                    entries = ledger.entries(run_id, family=True)
                    usage = summarize(entries)
                    for entry in entries:
                        role = str(entry.get("run_id", "")).partition(".")[2] or "main"
                        calls[role] = calls.get(role, 0) + 1
                except Exception:
                    pass  # The ledger is diagnostic. It must not hide the outcome of the attempt.
            if error := result.meta.get("error"):
                if error == "step limit":
                    raise _MaxTurns("Step limit reached")
                if error == "budget exhausted":
                    raise _MaxTurns("Model call limit reached")
                raise ValueError(str(error))
        if previous is not None:
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
        output.finish(redact.text(result.answer_text), usage, ases=telemetry)
        return 0
    except (Exception, _AttemptTerminated) as exc:
        if previous is not None:
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
        terminated = isinstance(exc, _AttemptTerminated)
        message = output.redact.text(str(exc) or type(exc).__name__)
        subtype = "error_max_turns" if isinstance(exc, (_MaxTurns, BudgetExhausted)) else "error_during_execution"
        output.finish(message, usage, ases=telemetry, error=True, subtype=subtype)
        print(f"ases-agent: {message}", file=sys.stderr, flush=True)
        return 128 + signal.SIGTERM if terminated else 1
    finally:
        # After a termination request, repeated signals must not replace the exit code while the process closes.
        if previous is not None and not terminated:
            signal.signal(signal.SIGTERM, previous)


def register(subparsers: argparse._SubParsersAction, name: str = "run") -> None:
    run = subparsers.add_parser(name, help="edit the task checkout using the runner's model proxy")
    run.add_argument("-m", "--model", help="provider/model, e.g. myai/code-model")
    run.add_argument("--dir", type=Path, default=Path("."), help="task directory (default: current directory)")
    run.add_argument("--format", choices=("stream-json", "default", "json"), default="stream-json",
                     help="cc stream-json (platform default), plain text, or OpenCode JSONL")
    run.add_argument("--pure", action="store_true", help="accepted for OpenCode runners; no plugins are loaded")
    run.add_argument("--dangerously-skip-permissions", action="store_true", help=argparse.SUPPRESS)
    run.add_argument("prompt", nargs="*", help="task text (default: stdin)")
    run.set_defaults(handler=_run)


def main(argv: Sequence[str] | None = None) -> int:
    if getattr(sys, "frozen", False):
        platform.restore_library_path(os.environ)
    _stdio()
    arguments = list(sys.argv[1:] if argv is None else argv)
    if len(arguments) >= 2 and arguments[0] == "-p":
        arguments = ["run", *arguments[2:], "--", arguments[1]]
    elif len(arguments) == 4 and arguments[0] == "run" and arguments[1] in {"-m", "--model"}:
        arguments.insert(3, "--")
    elif (len(arguments) >= 4 and arguments[0] == "run" and arguments[-3] in {"-m", "--model"}
          and arguments[-1].startswith("-") and "--" not in arguments
          and arguments[-1] not in {"-h", "--help", "--pure", "--dangerously-skip-permissions"}):
        # The platform passes the entire prompt as one final argv element.
        arguments.insert(-1, "--")
    parser = argparse.ArgumentParser(prog="ases-agent")
    parser.add_argument("-v", "--version", action="version", version=__version__)
    subparsers = parser.add_subparsers(required=True)
    register(subparsers)
    cli_eval.register(subparsers)
    args = parser.parse_args(arguments)
    try:
        return args.handler(args) or 0
    except (OSError, ValueError) as exc:
        parser.exit(2, f"ases-agent: {exc}\n")
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
