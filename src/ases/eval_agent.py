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
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit
from uuid import uuid4

from ases import __version__, abilities, cli_eval, config, platform
from ases.agent_package import AgentSettings
from ases.bench.schema import Task
from ases.cli_solve import solve_workspace
from ases.core.bash import run_bash
from ases.core.behavior import BehaviorCheck
from ases.core.edit_history import ReadHistory
from ases.core.edit_opening import OpeningReport
from ases.core.handoff import read_events
from ases.core.handoff_context import FINAL_CONTEXT
from ases.core.orchestrator import EditOptions, PromptOverflow
from ases.core.protocol import Action
from ases.core.source_metrics import source_steps
from ases.core.trace import TraceRecorder
from ases.eval_provider import parse_config, with_defaults
from ases.eval_stream import EvalStream
from ases.eval_tools import MAX_OUTPUT, RECOVERY_OUTPUT, EvalToolClient, ToolExchange, prompt_window, tools_for
from ases.eval_transport import attempt_transport
from ases.gateway.client import BudgetExhausted
from ases.ledger import Ledger, summarize
from ases.models import ModelProfile, completion_base_url, model_identity
from ases.privacy import SecretRedactor

MAX_STEPS = 200
STANDARD_MAX_STEPS = 400
MAX_CALLS = 800
# Aim to finish five minutes before the Eval runner's usual 4,800s limit.
# This only affects prompts. Neither cancel nor declare success on a timer.
_SOFT_FINISH_S = 4_500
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


def _model(route: str | None, *, opencode_alias: bool = False, window: int | None = None, recovery: bool = False,
           telemetry: dict | None = None) -> _AttemptModel:
    filename = os.environ.get("OPENCODE_CONFIG")
    path = Path(filename).expanduser().resolve() if filename else None
    route = route or os.environ.get("ANTHROPIC_MODEL")
    openai_base, anthropic_base = os.environ.get("OPENAI_BASE_URL"), os.environ.get("ANTHROPIC_BASE_URL")
    injected = openai_base or anthropic_base
    raw = os.environ.get("OPENCODE_CONFIG_CONTENT", "").strip() or None
    try:
        if raw is None and path is not None:
            raw = path.read_text(encoding="utf-8")
        cfg = parse_config(raw) if raw is not None else {}
    except (OSError, ValueError):
        if not (injected and route):
            raise
        cfg = {}
    route = route or cfg.get("model") or os.environ.get("ASES_MODEL")
    defaults: tuple[Path, ...] = ()
    # Both packaged arms resolve their upstream here, before the isolated
    # OpenCode child is given its own loopback-only configuration.
    if not injected and not os.environ.get("ASES_UPSTREAM_BASE_URL"):
        cfg, defaults = with_defaults(cfg, route)
        route = route or cfg.get("model")
    if not isinstance(route, str) or not route.strip():
        raise ValueError("Supply a model with --model provider/model")
    provider, sep, model = route.partition("/")
    if not sep:
        model, provider = provider, ""
    providers = cfg.get("provider", {})
    upstream_model = model if model and (provider == "myai" or isinstance(providers, dict) and provider in providers) else route
    # Older injected runs use the environment alone. A locked experiment also needs the
    # provider's declared capacity, including models stored under a local alias.
    providers = {} if injected and window is None else _object(providers, "provider")
    settings = _object(providers.get(provider, {}), "selected provider")
    models = _object(settings.get("models", {}), "provider models")
    definition = models.get(model, models.get(route))
    if definition is None:
        definition = next((entry for entry in models.values() if isinstance(entry, dict)
                           and entry.get("id") in (model, route)), {})
    definition = _object(definition, "model")
    limits = _object(definition.get("limit", {}), "model limit")
    context = limits.get("context", window or config.SMALL_WINDOW)
    max_output = None
    if window is not None:
        if type(context) is not int or context < 1:
            raise ValueError("Model context limit must be a positive integer")
        context = min(window, context)
        ceiling = RECOVERY_OUTPUT if recovery else MAX_OUTPUT
        output = limits.get("output", ceiling)
        if type(output) is not int or output < 1:
            raise ValueError("Model output limit must be a positive integer")
        max_output = min(output, ceiling)
        if definition.get("id", route) != route:
            upstream_model = definition["id"]
    if injected:
        anthropic = not openai_base
        key = os.environ.get("ANTHROPIC_AUTH_TOKEN" if anthropic else "OPENAI_API_KEY")
        base = injected
    else:
        anthropic = False
        options = _object(settings.get("options", {}), "provider options")
        base = options.get("baseURL") or os.environ.get("ASES_UPSTREAM_BASE_URL")
        if not base:
            if telemetry is not None:
                telemetry["opencode_config"] = ("no_default_file" if not defaults else
                                                "provider_not_found" if provider not in providers else "no_base_url")
            raise ValueError("Supply OPENAI_BASE_URL, ANTHROPIC_BASE_URL or provider.options.baseURL")
        base = _setting(base, "baseURL")
        if opencode_alias:
            upstream_model = definition.get("id", upstream_model)
        key = os.environ.get("OPENAI_API_KEY") or _setting(options.get("apiKey", ""), "apiKey")
    profile = ModelProfile("eval", completion_base_url(base), upstream_model, context, max_output=max_output,
                           _source=path, _config_sources=defaults)
    if defaults and telemetry is not None:
        telemetry["opencode_config"] = "default"
    return _AttemptModel(profile, route, key or None, anthropic)


def _attempt_secrets(*values: str | None) -> tuple[str, ...]:
    return tuple(value for value in values
                 if value and len(value) >= 12 and value.strip("/ ").casefold().replace("_", "-") not in _PLACEHOLDERS)


def _cutoff_samples(steps: list[int], turns: int, entries: list[dict], run_id: str) -> list[dict]:
    """Never shift billing rows onto the wrong turn after retries or failed calls."""
    main = [row for row in entries if row.get("run_id") == run_id]
    aligned = len(main) == turns and all(row.get("status") == 200 and not row.get("rejected") for row in main)
    samples = []
    for step in steps:
        sample = {"step": step}
        if aligned:
            for name, pos in (("before", step - 2), ("at", step - 1), ("after", step)):
                if not 0 <= pos < len(main):
                    continue
                row = main[pos]
                if not row.get("unmetered") and not row.get("usage_estimated") and row.get("prompt_tokens"):
                    sample[name] = [row["prompt_tokens"], row.get("cache_hit")]
        samples.append(sample)
    return samples


def _opening_counts(report: OpeningReport, entries: list[dict]) -> dict[str, int]:
    """Only opening experts have used this ledger role before the first main turn."""
    counts = {"opening_regions": report.regions, "opening_replies": report.replies,
              "opening_ms": report.elapsed_ms, "opening_calls": len(entries)}
    if report.evidence is not None:
        counts["opening_evidence"] = report.evidence
    usage = summarize(entries)
    if not usage["unmetered"]:
        counts["opening_tokens"] = usage["prompt_tokens"] + usage["completion_tokens"]
    # Match half-open intervals at the local gateway. Queuing at the provider
    # is outside our visibility. Never infer concurrency from the pool size.
    edges = []
    for entry in entries:
        if entry.get("pre_rejected") or entry.get("budget_exhausted"):
            continue
        if "ts" not in entry or not entry.get("secs"):
            return counts
        edges.extend(((entry["ts"], 1), (entry["ts"] + entry["secs"], -1)))
    active = peak = 0
    for _, delta in sorted(edges):
        active += delta
        peak = max(peak, active)
    counts["opening_peak"] = peak
    return counts


def _handoff_counts(state_dir: Path, run_id: str) -> dict[str, int]:
    """Measure claims retained and reviewed, without grading them or exporting their contents."""
    counts = {}
    board = state_dir / "board" / f"{run_id}.json"
    if board.is_file():
        entries = json.loads(board.read_text(encoding="utf-8"))["entries"]
        reviewed = sum(entry["status"] in ("verified", "refuted") for entry in entries)
        counts.update(board_claims=len(entries), reviewed_claims=reviewed,
                      stale_claims=sum(entry["status"] == "stale" for entry in entries),
                      conflicting_claims=sum(entry["status"] == "conflict" for entry in entries))
    path = state_dir / "handoffs" / f"{run_id}.jsonl"
    if not path.is_file():
        return counts
    sent = set()
    for event in read_events(path):
        if event.kind != "claim":
            continue
        claims = {(claim.item, claim.evidence, claim.polarity) for claim in event.claims
                  if claim.verdict != "dependency"}
        if event.src.startswith("expert:") and event.dst in ("board", "orchestrator"):
            sent.update(claims)
        elif event.dst == FINAL_CONTEXT:
            counts.update(expert_claims=len(sent), retained_claims=len(sent & claims))
    return counts


def _package_settings() -> AgentSettings:
    try:
        raw = pkgutil.get_data(__package__, abilities.CONFIG_FILE)
    except FileNotFoundError:
        return AgentSettings()
    except OSError as exc:
        if exc.errno == 0:  # zipimport uses errno 0 for an absent entry
            return AgentSettings()
        raise ValueError("无法读取打包的能力设置。请重新打包 ASES。") from None
    if raw is None:
        return AgentSettings()
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        raise ValueError("打包的能力设置格式有误。请重新打包 ASES。") from None
    if (not isinstance(data, dict) or data.keys() - {"abilities", "window", "opencode", "time_limit_s", "knockout"}
            or not isinstance(data.get("abilities"), list)):
        raise ValueError("打包的能力设置格式有误。请重新打包 ASES。")
    return AgentSettings.validated(data["abilities"], data.get("window"), data.get("opencode"),
                                   data.get("time_limit_s"), data.get("knockout"))


def _trace_dir() -> Path | None:
    """Directory to archive this attempt's trace, or ``None`` when tracing is not requested.

    An eval runner opts in by pointing ``ASES_TRACE_DIR`` at a directory it collects. Producing
    no trace otherwise keeps a bare ``ases-agent run`` from writing (potentially very large)
    event streams that nobody reads. Files are named ``<run>.jsonl`` and ``<run>.spans.json`` so
    the download side (``eval_archive``) recognises them as ``trace``.
    """
    override = os.environ.get("ASES_TRACE_DIR", "").strip()
    return Path(override).expanduser() if override else None


def _open_trace(run_id: str, profile: ModelProfile, ledger: Ledger,
                redact: SecretRedactor) -> TraceRecorder | None:
    """Start a per-attempt trace. It is diagnostic only, so a failure must never stop the run."""
    directory = _trace_dir()
    if directory is None:
        return None
    try:
        return TraceRecorder(directory / f"{run_id}.json", run_id,
                             window=profile.context_window, redact=redact.text,
                             ledger=ledger, model_info=model_identity(profile))
    except Exception:  # tracing is a side channel; degrade silently
        return None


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
        telemetry = {"ases": ases} if "window" in ases or "opencode" in ases or "retrievals" in ases else {}
        if error:
            if self.json_lines:
                self.event("error", error={"name": "UnknownError", "data": {"message": text}}, **telemetry)
            return
        self.part("text", text=text)
        written = totals.get("cache_write", 0)
        self.part("step-finish", reason="stop", cost=totals.get("cost_usd", 0), **telemetry,
                  tokens={"input": totals.get("cache_miss", 0) - written, "output": totals.get("completion_tokens", 0),
                          "reasoning": 0, "cache": {"read": totals.get("cache_hit", 0), "write": written}})


class _AttemptTerminated(BaseException):
    pass


class _MaxTurns(RuntimeError):
    pass


class _AttemptExpired(BaseException):
    """Unwind through the agent's retry handlers, including during model or tool calls."""


@contextmanager
def _attempt_limit(seconds: int | None, telemetry: dict) -> Iterator[None]:
    if seconds is None:
        yield
        return

    # The uploaded Linux executable owns this process. The Windows portal only builds the package.
    def expire(signum: int, frame: object) -> None:
        raise _AttemptExpired

    telemetry["time_limit_s"] = seconds
    previous = signal.signal(signal.SIGALRM, expire)
    try:
        signal.alarm(seconds)
        yield
    except _AttemptExpired:
        telemetry["timed_out"] = True
        raise _MaxTurns(f"Quick check reached the {seconds}s agent time limit") from None
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)


def _terminate(signum: int, frame: object) -> None:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    raise _AttemptTerminated("Attempt stopped by SIGTERM")


def _stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        if reconfigure := getattr(stream, "reconfigure", None):
            reconfigure(encoding="utf-8", errors="backslashreplace")


def _run(args: argparse.Namespace) -> int:
    started = time.monotonic()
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
        settings = _package_settings()
        selected = settings.abilities
        telemetry["abilities"] = list(selected)
        exchange.tools = {} if settings.opencode == "native" else tools_for(selected)
        workdir = args.dir.resolve()
        if not workdir.is_dir():
            raise ValueError("Task workdir must be a directory")
        prompt = " ".join(args.prompt)
        if not prompt and not sys.stdin.isatty():
            prompt = sys.stdin.read()
        if not prompt.strip():
            raise ValueError("Supply a task prompt as an argument or on stdin")
        selection = _model(args.model, opencode_alias=args.format == "json", window=settings.window,
                           telemetry=telemetry, recovery=settings.opencode != "native")
        profile, key = selection.profile, selection.key
        if settings.window is not None:
            telemetry.update(requested_window=settings.window, window=profile.context_window)
        prefix = urlsplit(profile.base_url).path.removesuffix("/v1").rstrip("/")
        secrets = (*injected_secrets, *_attempt_secrets(key, prefix))
        redact = output.redact = SecretRedactor(None, base_url=profile.base_url, secrets=secrets)
        task = Task(output.session, "U1", 0, 0, redact.text(prompt))

        def activity(event: dict) -> None:
            if event["type"] == "activity":
                detail = event["detail"]
                if not detail.startswith(event["kind"] + " "):
                    detail = f"{event['kind']} {detail}"
                print(redact.text(detail)[:300], file=sys.stderr, flush=True)

        def opening(report: OpeningReport) -> None:
            telemetry.update(_opening_counts(report, ledger.entries(run_id + ".expert")))
            activity({"type": "activity", "kind": "opening",
                      "detail": f"{report.replies}/{report.regions} regional replies in {report.elapsed_ms} ms"})

        def on_action(action: Action, result: str | None) -> None:
            if stream is not None:
                stream.action(action, None if result is None else result + exchange.notice)
            if result is not None:
                exchange.observed(redact.text(result))

        output.start(workdir, selection.route)
        window = (profile.context_window if settings.opencode == "native"
                  else prompt_window(profile.context_window, exchange.tools))
        if window <= 0:
            raise PromptOverflow("Model context window is too small for the 16384-token output allowance and tools")
        bash = partial(run_bash, private_values=tuple(value for value in (key, profile.base_url) if value),
                       redact=redact.text)
        names = {action: name for name, action in exchange.actions.items()} if selected != abilities.ALL else None
        standard = settings.opencode == "scout" and settings.window == 200_000 and settings.time_limit_s is None
        if standard:
            exchange.recovery.finish_by = started + _SOFT_FINISH_S
            # Keep the same short history after the first recovery action. No
            # change to the output allowance, retry limit or expert trigger.
            exchange.recovery.focus_on_first = True
            exchange.recovery.history = ReadHistory()
            exchange.recovery.behavior = BehaviorCheck()
        parallel = standard and "experts" in selected
        edit = EditOptions(tool_mode=True, bash=bash, defer_index=True, show_map="map" in selected,
                           tool_names=names, on_split=split, recovery=exchange.recovery,
                           on_opening=opening if parallel else None)
        with TemporaryDirectory(prefix="ases-eval-") as temp, _attempt_limit(settings.time_limit_s, telemetry):
            state_dir = Path(temp)
            opencode = None
            if settings.opencode:
                from ases.eval_bundle import VERSION, extract_opencode
                from ases.eval_opencode import OpenCodeRun

                telemetry.update(opencode=settings.opencode, opencode_version=VERSION)
                opencode = OpenCodeRun(extract_opencode(state_dir), settings.opencode, stream)
                if settings.opencode == "native":
                    from ases.core.git_patch import initial_paths
                    from ases.eval_patch import expose_new_files

                    before = initial_paths(workdir)
            ledger = Ledger(state_dir / "ledger.jsonl")
            ledger.set_run_caps(run_id, (MAX_CALLS, None))
            trace = _open_trace(run_id, profile, ledger, redact)
            trace_outcome = "error"
            try:
                result = solve_workspace(task, workdir, state_dir, window=window,
                                         techniques=abilities.techniques(selected),
                                         multi_agent="experts" in selected or "consult" in selected,
                                         max_steps=STANDARD_MAX_STEPS if standard else MAX_STEPS,
                                         max_calls=MAX_CALLS, profile=profile, key=key, redact=redact,
                                         ledger=ledger, run_id=run_id, emit=activity,
                                         upstream=attempt_transport(profile, anthropic=selection.anthropic,
                                                                    original_model=selection.route, max_calls=MAX_CALLS),
                                         client_factory=partial(EvalToolClient, exchange=exchange,
                                                                context_window=profile.context_window,
                                                                recovery_output=profile.max_output or MAX_OUTPUT),
                                         on_action=on_action, edit_options=edit, opencode=opencode,
                                         on_region_count=regions if "map" in selected else None,
                                         reply_redactor=SecretRedactor(None, secrets=secrets),
                                         trace=trace)
                trace_outcome = "ok" if not result.meta.get("error") else "error"
                if "source_metrics" in result.meta:
                    telemetry.update(result.meta["source_metrics"])
                    if steps := source_steps(result.meta):
                        telemetry["source_steps"] = steps
            finally:
                if trace is not None:
                    trace.finalize(outcome=trace_outcome)
                telemetry.update(exchange.recovery.telemetry())
                if opencode is not None:
                    telemetry.update(opencode_status=opencode.status, opencode_steps=opencode.steps)
                    if opencode.handoff:
                        telemetry["scout_handoff"] = opencode.handoff
                try:
                    entries = ledger.entries(run_id, family=True)
                    if steps := exchange.recovery.reasoning_steps:
                        telemetry["reasoning_samples"] = _cutoff_samples(
                            steps, exchange.recovery.turn_counts.total(), entries, run_id)
                    usage = summarize(entries)
                    if settings.window is not None:
                        telemetry.update({field: usage[field] for field in ("unmetered", "rejected", "max_delivered_tokens")})
                    for entry in entries:
                        role = str(entry.get("run_id", "")).partition(".")[2] or "main"
                        calls[role] = calls.get(role, 0) + 1
                    if settings.window is not None:
                        telemetry.update(_handoff_counts(state_dir, run_id))
                except Exception:
                    pass  # The ledger is diagnostic. It must not hide the outcome of the attempt.
            if error := result.meta.get("error"):
                if error == "step limit":
                    raise _MaxTurns("Step limit reached")
                if error == "budget exhausted":
                    raise _MaxTurns("Model call limit reached")
                raise ValueError(str(error))
            if settings.opencode == "native":
                telemetry["new_files"] = expose_new_files(workdir, before)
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
