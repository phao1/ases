"""ASES as a single-task executable for an OpenCode-style evaluation runner."""

import argparse
import json
import os
import re
import signal
import sys
import threading
import time
from collections.abc import Sequence
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit
from uuid import uuid4

from ases import __version__, cli_eval, config
from ases.bench.schema import Task
from ases.cli_solve import solve_workspace
from ases.core.techniques import Techniques
from ases.eval_stream import EvalStream
from ases.eval_tools import EvalToolClient, ToolExchange
from ases.eval_transport import attempt_transport
from ases.ledger import Ledger
from ases.models import ModelProfile, completion_base_url
from ases.privacy import SecretRedactor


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


def _model(route: str | None, *, opencode_alias: bool = False) -> tuple[ModelProfile, str | None, bool]:
    filename = os.environ.get("OPENCODE_CONFIG")
    path = Path(filename).resolve() if filename else None
    route = route or os.environ.get("ANTHROPIC_MODEL")
    openai_base, anthropic_base = os.environ.get("OPENAI_BASE_URL"), os.environ.get("ANTHROPIC_BASE_URL")
    injected = openai_base or anthropic_base
    raw = os.environ.get("OPENCODE_CONFIG_CONTENT")
    cfg = {}
    if not (injected and route):
        if raw is None and path is not None:
            raw = path.read_text(encoding="utf-8")
        cfg = _object(json.loads(raw) if raw is not None else {}, "OpenCode config")
    route = route or cfg.get("model") or os.environ.get("ASES_MODEL")
    if not isinstance(route, str) or not route.strip():
        raise ValueError("Supply a model with --model provider/model")
    if injected:
        anthropic = not openai_base
        key = os.environ.get("ANTHROPIC_AUTH_TOKEN" if anthropic else "OPENAI_API_KEY")
        profile = ModelProfile("eval", completion_base_url(injected), route, config.SMALL_WINDOW, _source=path)
        return profile, key, anthropic
    provider, sep, model = route.partition("/")
    if not sep:
        model, provider = provider, ""
    providers = _object(cfg.get("provider", {}), "provider")
    settings = _object(providers.get(provider, {}), "selected provider")
    options = _object(settings.get("options", {}), "provider options")
    models = _object(settings.get("models", {}), "provider models")
    definition = _object(models.get(model, {}), "model")
    limits = _object(definition.get("limit", {}), "model limit")
    base = options.get("baseURL") or os.environ.get("ASES_UPSTREAM_BASE_URL")
    if not base:
        raise ValueError("Supply OPENAI_BASE_URL, ANTHROPIC_BASE_URL or provider.options.baseURL")
    context = limits.get("context", config.SMALL_WINDOW)
    upstream_model = definition.get("id", model) if opencode_alias else route
    profile = ModelProfile("eval", completion_base_url(_setting(base, "baseURL")), upstream_model,
                           context, max_output=limits.get("output"), _source=path)
    key = os.environ.get("OPENAI_API_KEY") or _setting(options.get("apiKey", ""), "apiKey")
    return profile, key or None, False


class _Output:
    def __init__(self, json_lines: bool) -> None:
        self.json_lines = json_lines
        self.session = "ses_" + uuid4().hex
        self.message = "msg_" + uuid4().hex
        self.redact = SecretRedactor(None)

    def event(self, kind: str, **fields: object) -> None:
        data = {"type": kind, "timestamp": time.time_ns() // 1_000_000, "sessionID": self.session, **fields}
        print(json.dumps(data, ensure_ascii=False), flush=True)

    def part(self, kind: str, **fields: object) -> None:
        if self.json_lines:
            self.event(kind.replace("-", "_"), part={"type": kind, "id": "prt_" + uuid4().hex,
                       "sessionID": self.session, "messageID": self.message, **fields})
        elif kind == "text":
            print(fields["text"], flush=True)

    def start(self, cwd: Path, model: str) -> None:
        self.part("step-start")

    def finish(self, text: str, totals: dict, *, error: bool = False) -> None:
        if error:
            if self.json_lines:
                self.event("error", error={"name": "UnknownError", "data": {"message": text}})
            return
        self.part("text", text=text)
        self.part("step-finish", reason="stop", cost=totals["cost_usd"],
                  tokens={"input": totals["cache_miss"], "output": totals["completion_tokens"], "reasoning": 0,
                          "cache": {"read": totals["cache_hit"], "write": 0}})


class _AttemptTerminated(RuntimeError):
    pass


def _terminate(signum: int, frame: object) -> None:
    raise _AttemptTerminated("Attempt stopped by SIGTERM")


def _run(args: argparse.Namespace) -> int:
    run_id = f"C-eval-{uuid4().hex}-r0"
    exchange = ToolExchange(run_id)
    stream = EvalStream(exchange) if args.format == "stream-json" else None
    output = stream or _Output(args.format == "json")
    usage = {}
    previous = signal.signal(signal.SIGTERM, _terminate) if threading.current_thread() is threading.main_thread() else None
    try:
        workdir = args.dir.resolve()
        if not workdir.is_dir():
            raise ValueError("Task workdir must be a directory")
        prompt = " ".join(args.prompt)
        if not prompt and not sys.stdin.isatty():
            prompt = sys.stdin.read()
        if not prompt.strip():
            raise ValueError("Supply a task prompt as an argument or on stdin")
        profile, key, anthropic = _model(args.model, opencode_alias=args.format == "json")
        prefix = urlsplit(profile.base_url).path.removesuffix("/v1").rstrip("/")
        redact = output.redact = SecretRedactor(key, base_url=profile.base_url, secrets=(prefix,))
        task = Task(output.session, "U1", 0, 0, redact.text(prompt))
        budget = config.Budget()

        def activity(event: dict) -> None:
            if event["type"] == "activity":
                print(redact.text(f"{event['kind']} {event['detail']}")[:300], file=sys.stderr, flush=True)

        output.start(workdir, profile.model)
        with TemporaryDirectory(prefix="ases-eval-") as temp:
            state_dir = Path(temp)
            ledger = Ledger(state_dir / "ledger.jsonl")
            ledger.set_run_caps(run_id, budget.c_task_caps(0))
            try:
                result = solve_workspace(task, workdir, state_dir, window=min(profile.context_window, config.SMALL_WINDOW),
                                         techniques=Techniques(index="knowledge", protocol="v2"),
                                         max_calls=budget.per_c_run_calls, profile=profile, key=key, redact=redact,
                                         ledger=ledger, run_id=run_id, emit=activity,
                                         upstream=attempt_transport(profile, anthropic=anthropic),
                                         client_factory=partial(EvalToolClient, exchange=exchange) if stream else None,
                                         on_action=stream.action if stream else None)
            finally:
                usage = ledger.summary(run_id, family=True)
            if error := result.meta.get("error"):
                raise ValueError(str(error))
        output.finish(redact.text(result.answer_text), usage)
        return 0
    except (ValueError, OSError, RuntimeError) as exc:
        message = output.redact.text(str(exc))
        output.finish(message, usage, error=True)
        print(f"ases-agent: {message}", file=sys.stderr, flush=True)
        return 128 + signal.SIGTERM if isinstance(exc, _AttemptTerminated) else 1
    finally:
        if previous is not None:
            signal.signal(signal.SIGTERM, previous)


def register(subparsers: argparse._SubParsersAction, name: str = "run") -> None:
    run = subparsers.add_parser(name, help="edit the task checkout using the runner's model proxy")
    run.add_argument("-m", "--model", help="provider/model, e.g. myai/code-model")
    run.add_argument("--dir", type=Path, default=Path("."), help="task directory (default: current directory)")
    run.add_argument("--format", choices=("stream-json", "default", "json"), default="stream-json",
                     help="cc stream-json (platform default), plain text, or OpenCode JSONL")
    run.add_argument("--pure", action="store_true", help="accepted for OpenCode runners; no plugins are loaded")
    run.add_argument("prompt", nargs="*", help="task text (default: stdin)")
    run.set_defaults(handler=_run)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="ases-agent")
    parser.add_argument("-v", "--version", action="version", version=__version__)
    subparsers = parser.add_subparsers(required=True)
    register(subparsers)
    cli_eval.register(subparsers)
    args = parser.parse_args(argv)
    try:
        return args.handler(args) or 0
    except (OSError, ValueError) as exc:
        parser.exit(2, f"ases-agent: {exc}\n")
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
