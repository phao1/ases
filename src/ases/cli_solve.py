"""Run a standalone ASES turn and stream its JSONL events."""

import argparse
import json
import math
import os
import re
import sys
import threading
import time
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TextIO
from uuid import uuid4

from ases import config, platform, tokens
from ases.agents.pi import LocalPiRunner
from ases.bench.runners import infra_error
from ases.bench.schema import QA_TYPES, Task
from ases.context import ContextSpace, references
from ases.core import index_cache, orchestrator
from ases.core.edit_opening import SCOUT_HEADING
from ases.core.handoff import HandoffRecorder
from ases.core.messages import PROTOCOLS
from ases.core.source_metrics import source_steps
from ases.core.techniques import SPLIT_MODES, Techniques
from ases.core.trace import TraceRecorder
from ases.eval_opencode import OpenCodeRun, streaming_adapter
from ases.gateway.client import BudgetExhausted, ContextOverflow, ProxyClient
from ases.gateway.proxy import Upstream, make_server
from ases.index import codegraph
from ases.knowledge import PROFILES
from ases.ledger import Ledger
from ases.model_options import add_model_args, profile_from_args
from ases.models import ModelProfile, model_identity
from ases.paths import windows_filename
from ases.privacy import SecretRedactor
from ases.repository import excluded


@dataclass(frozen=True)
class Turn:
    prompt: str
    final_message: str
    scratchpad: str


def register(subparsers: argparse._SubParsersAction) -> None:
    solve = subparsers.add_parser("solve", help="solve one turn in a local workspace")
    solve.add_argument("--workdir", type=Path, required=True)
    prompt = solve.add_mutually_exclusive_group(required=True)
    prompt.add_argument("--prompt")
    prompt.add_argument("--prompt-file", type=Path)
    prompt.add_argument("--prompt-env", metavar="VAR")
    solve.add_argument("--mode", choices=("edit", "qa"), default="edit")
    solve.add_argument("--index-profile", choices=PROFILES)
    solve.add_argument("--protocol", choices=PROTOCOLS)
    solve.add_argument("--tech", action="append", default=[], metavar="NAME=VALUE[,NAME=VALUE]")
    solve.add_argument("--split", choices=SPLIT_MODES, help="alias for --tech split=…")
    solve.add_argument("--window", type=int, default=200_000)
    add_model_args(solve)
    solve.add_argument("--model")
    solve.add_argument("--pi-bin", default="pi")
    solve.add_argument("--node-bin", default="node")
    solve.add_argument("--state-dir", type=Path)
    solve.add_argument("--session-id")
    solve.add_argument("--context-policy", choices=("fifo", "addressed"),
                       default=os.getenv("ASES_CONTEXT_POLICY", "addressed"))
    solve.add_argument("--skill", action="append", default=[], metavar="NAME=TEXT")
    solve.add_argument("--memory", action="append", default=[], metavar="KEY=TEXT")
    solve.add_argument("--budget-usd", "--budget", type=float, default=2.0)
    solve.add_argument("--max-calls", type=int, default=300)
    solve.add_argument("--events", default="-", metavar="-|FILE")
    solve.set_defaults(handler=_run)


def _read_prompt(args: argparse.Namespace, profile: ModelProfile) -> str:
    if args.prompt is not None:
        return args.prompt
    if args.prompt_file is not None:
        path = args.prompt_file.resolve()
        if path in profile.private_paths() or any(excluded(part) for part in (*args.prompt_file.parts, *path.parts)):
            raise ValueError("Provide the prompt in a separate file")
        return path.read_text(encoding="utf-8")
    prompt = os.environ.get(args.prompt_env)
    if prompt is None:
        raise ValueError("Prompt environment variable is unset")
    return prompt


def _with_history(prompt: str, turns: list[Turn], window: int, *, space: ContextSpace | None = None) -> str:
    header = "## Previous turns\n"
    template = "User: {}\nAssistant: {}\nScratchpad: {}\n\n"
    labels = tokens.estimate(template.format("", "", ""))
    remaining = window // 20 - tokens.estimate(header)
    blocks = {}
    order = list(reversed(range(len(turns))))
    previous = []
    pinned = set()
    if space is not None:
        for i, turn in enumerate(turns, 1):
            body = template.format(turn.prompt, turn.final_message, turn.scratchpad)
            previous.append(space.put("user", str(i), body, producer="session", refs=references(body)).address)
        current = space.put("user", str(len(turns) + 1), prompt, producer="user", refs=references(prompt))
        if space.addressed:
            pinned = space.dependencies(prompt) & set(previous)
            space.pinned.update(pinned)
            order.sort(key=lambda i: (previous[i] in pinned, space.access[previous[i]]), reverse=True)
    for i in order:
        turn = turns[i]
        keep = bool(previous and previous[i] in pinned)
        if remaining <= labels + 3 and not keep:
            break
        fields = (turn.prompt, turn.final_message, turn.scratchpad)
        block = template.format(*fields)
        if tokens.estimate(block) > remaining and not keep:
            limit = (remaining - labels) // 3
            block = template.format(*(tokens.truncate_to(value, limit) for value in fields))
        blocks[i] = block
        remaining -= tokens.estimate(block)
    summary = ""
    if space is not None:
        dropped = [a for i, a in enumerate(previous) if i not in blocks]
        space.turns = []
        space.history_index = []
        if space.addressed and dropped:
            # The summary remains addressable even when the history slice is completely full.
            item = space.compact(f"turn1-{len(turns)}", dropped, min(128, max(16, window // 100)))
            space.history_index.append(item.address)
            if remaining >= item.tokens + 24:
                space.turns.append(item.address)
                summary = f"Earlier turns ({item.address}): {item.content}\n"
        for i in sorted(blocks):
            address = previous[i]
            if blocks[i] != space.segments[address].content:
                address = space.put("summary", f"turn{i + 1}", blocks[i], originals=[address],
                                    refs=space.segments[address].refs).address
                space.history_index.append(address)
            space.turns.append(address)
        space.turns.append(current.address)
    if not blocks and not summary:
        return prompt
    return header + summary + "".join(blocks[i] for i in sorted(blocks)) + "## Current request\n" + prompt


def _load_session(path: Path, *, resume: bool) -> list[Turn]:
    if not resume:
        return []
    if path.is_symlink():
        raise ValueError("Session file must be a regular file")
    data = json.loads(path.read_text(encoding="utf-8"))
    return [Turn(**turn) for turn in data["turns"]]


def _save_session(path: Path, turns: list[Turn]) -> None:
    with TemporaryDirectory(dir=path.parent) as temp:
        staged = Path(temp) / "session.json"
        staged.write_text(json.dumps({"turns": [asdict(turn) for turn in turns]}) + "\n",
                          encoding="utf-8", newline="\n")
        platform.atomic_replace(staged, path)


def solve_workspace(task: Task, workdir: Path, state_dir: Path, *, window: int,
                    techniques: Techniques, max_calls: int, profile: ModelProfile, key: str | None,
                    redact: SecretRedactor, ledger: Ledger, run_id: str, emit: Callable[[dict], None],
                    pi_bin: str | None = None, node_bin: str = "node", upstream: Upstream | None = None,
                    client_factory: Callable[..., ProxyClient] | None = None,
                    on_action: orchestrator.ActionObserver | None = None, max_steps: int | None = None,
                    edit_options: orchestrator.EditOptions = orchestrator.EditOptions(),
                    reply_redactor: SecretRedactor | None = None, multi_agent: bool = True,
                    on_region_count: Callable[[int], None] | None = None,
                    opencode: OpenCodeRun | None = None, trace: TraceRecorder | None = None) -> orchestrator.SolveOutcome:
    if opencode and upstream:
        upstream = streaming_adapter(upstream, opencode=opencode)
    redactors = {"redactor": redact, "reply_redactor": reply_redactor} if reply_redactor is not None else {}
    with make_server(0, key, ledger, math.inf, profile=profile, upstream=upstream, **redactors) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        try:
            port = server.server_port
            if opencode:
                text = opencode.run(task.prompt, workdir, state_dir, port=port, profile=profile, run_id=run_id,
                                    redact=redact)
                if opencode.mode == "native":
                    return orchestrator.SolveOutcome(text, {"steps": opencode.steps})
                task = replace(task, prompt=task.prompt + SCOUT_HEADING + text)
            recorder = HandoffRecorder(state_dir / "handoffs" / f"{run_id}.jsonl", run_id, redact=redact.text)
            selected = techniques.for_run(multi_agent=multi_agent, qa=task.type in QA_TYPES)
            omit = profile.private_paths()
            if edit_options.show_map:
                index = index_cache.load_or_build(workdir, state_dir, run_id=run_id, window=window,
                                                  profile=selected.index, omit=omit, trace=trace, trigger="solve")
            else:
                index = orchestrator.Index(codegraph.CodeGraph(workdir), "", [], orchestrator.Budgets.for_window(window),
                                           omit=omit)
            llm = (client_factory or ProxyClient)(port=port, model=profile.model, timeout_s=profile.client_timeout_s)
            pi = (LocalPiRunner(pi_bin, node_bin, port=port, runs_dir=state_dir / "pi",
                                profile=profile, redact=redact) if pi_bin else None)
            return orchestrator.solve(task, workdir, llm=llm, pi=pi, run_id=run_id, window=window,
                                      index=index, on_event=emit, standalone=True, recorder=recorder,
                                      techniques=techniques, state_dir=state_dir, max_calls=max_calls, on_action=on_action,
                                      max_steps=max_steps, edit_options=edit_options, multi_agent=multi_agent,
                                      on_region_count=on_region_count, trace=trace)
        finally:
            server.shutdown()
            thread.join()


def _status(exc: Exception | None, outcome: orchestrator.SolveOutcome | None, entries: list[dict],
            summary: dict, budget: config.Budget, window: int, *, priced: bool) -> tuple[int, str]:
    if isinstance(exc, orchestrator.PromptOverflow):
        return 4, str(exc)
    overflow = sum(bool(entry.get("context", {}).get("reasoning_overflow")) for entry in entries)
    if isinstance(exc, ContextOverflow) or summary["rejected"] > overflow:
        return 4, f"A request exceeded the {window}-token context window"
    if (isinstance(exc, BudgetExhausted) or any(entry.get("budget_exhausted") for entry in entries)
            or summary["n_calls"] > budget.per_c_run_calls or priced and summary["cost_usd"] > budget.per_c_run_usd):
        return 3, "ASES budget exhausted"
    if exc is not None:
        return 1, infra_error(entries) or str(exc) or type(exc).__name__
    assert outcome is not None
    if error := outcome.meta.get("error"):
        return 1, infra_error(entries) or str(error)
    return 0, ""


def _turn(args: argparse.Namespace, key: str | None, stream: TextIO,
          profile: ModelProfile, redact: SecretRedactor) -> int:
    def emit(event: dict) -> None:
        safe = {name: redact.json(value) if name != "type" else value for name, value in event.items()}
        if event["type"] == "activity":
            safe["detail"] = safe["detail"][:300]
        print(json.dumps(safe, allow_nan=False), file=stream, flush=True)

    session_id = f"ases-{uuid4().hex[:12]}" if args.session_id is None else args.session_id
    emit({"type": "session_started", "session_id": session_id})
    summary: dict = {}
    try:
        if (not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", session_id)
                or platform.WINDOWS and not windows_filename(f"{session_id}.json")):
            raise ValueError("Invalid session ID")
        try:
            profile.check_window("C", args.window)
        except ValueError as exc:
            raise orchestrator.PromptOverflow(str(exc)) from None
        if not key and profile.needs_key:
            raise ValueError("The model profile needs an API key")
        if not math.isfinite(args.budget_usd) or min(args.budget_usd, args.max_calls) < 0:
            raise ValueError("Budget and call limits must be finite and nonnegative")
        workdir = args.workdir.resolve()
        if not workdir.is_dir():
            raise ValueError("Workdir must be a directory")
        state_dir = (args.state_dir or workdir / ".ases").resolve()
        prompt = redact.text(_read_prompt(args, profile))
        session = state_dir / "sessions" / f"{session_id}.json"
        session.parent.mkdir(parents=True, exist_ok=True)
        with session.with_suffix(".lock").open("a+b") as lock:
            platform.lock_file(lock)
            turns = _load_session(session, resume=args.session_id is not None)
            qa = args.mode == "qa"
            budget = config.Budget(per_c_run_usd=args.budget_usd, per_c_run_calls=args.max_calls)
            ledger = Ledger(state_dir / "ledger.jsonl")
            run_id = f"C-solve-{uuid4().hex}-r0"
            attempt = time.time()
            ledger.set_attempt_start(run_id, attempt)
            ledger.set_run_caps(run_id, budget.c_task_caps(0))
            trace = TraceRecorder(state_dir / "traces" / f"{run_id}.json", run_id, window=args.window,
                                  protocol=args.protocol or "", redact=redact.text, ledger=ledger,
                                  model_info=model_identity(profile))
            outcome = exc = None
            try:
                trace.space.addressed = args.context_policy == "addressed"
                if not trace.space.addressed and (args.skill or args.memory):
                    raise ValueError("Skill and memory lookup need --context-policy addressed")
                for kind in ("skill", "memory"):
                    for entry in getattr(args, kind):
                        name, sep, text = entry.partition("=")
                        if not sep or not text or not re.fullmatch(r"[\w.-]{1,80}", name):
                            raise ValueError(f"Expected --{kind} NAME=TEXT")
                        trace.space.put(kind, name, redact.text(text), producer="user", version=kind == "skill")
                task = Task(session_id, "T2" if qa else "T3", repo_seed=0, repo_tokens=0,
                            prompt=_with_history(prompt, turns, args.window, space=trace.space),
                            tools_mode="readonly" if qa else "full")
                trace.instant("context.history", "context", args={
                    "turns": [trace.space.segments[a].metadata() for a in trace.space.turns],
                    "summaries": [trace.space.segments[a].metadata() for a in trace.space.history_index],
                    "policy": args.context_policy, "pinned": sorted(map(str, trace.space.pinned))})
                outcome = solve_workspace(task, workdir, state_dir, window=args.window, techniques=args.techniques,
                                          max_calls=args.max_calls, profile=profile, key=key, redact=redact,
                                          ledger=ledger, run_id=run_id, emit=emit, pi_bin=args.pi_bin,
                                          node_bin=args.node_bin, trace=trace)
            except Exception as error:
                exc = error
            finally:
                trace.finalize(outcome="ok" if outcome is not None and not outcome.meta.get("error") else "error")
            entries = ledger.entries(run_id, family=True, since=attempt)
            summary = ledger.summary(run_id, family=True, since=attempt)
            status, message = _status(exc, outcome, entries, summary, budget, args.window, priced=profile.has_price)
            if status == 0:
                assert outcome is not None
                json.dumps(outcome.answer, allow_nan=False)
                turns.append(Turn(prompt, redact.text(outcome.answer_text), redact.text(outcome.scratchpad)))
                _save_session(session, turns)
    except orchestrator.PromptOverflow as exc:
        status, message = 4, str(exc)
    except Exception as exc:
        status, message = 1, str(exc) or type(exc).__name__

    emit({"type": "usage", "input_tokens": summary.get("prompt_tokens", 0),
          "cached_input_tokens": summary.get("cache_hit", 0), "output_tokens": summary.get("completion_tokens", 0),
          **({"usage_estimated": summary["usage_estimated"]} if summary.get("usage_estimated") else {})})
    if status:
        emit({"type": "error", "message": message})
    else:
        emit({"type": "message", "text": outcome.answer_text})
        completed = {"type": "turn_completed", "final_message": outcome.answer_text, "answer": outcome.answer,
                     "calls": summary["n_calls"], "cost_usd": summary["cost_usd"],
                     "max_delivered_tokens": summary["max_delivered_tokens"], "window": args.window}
        if outcome.meta.get("protocol") == "v2":
            meta = {key: outcome.meta[key] for key in ("protocol", "unverified_items", "conflicts", "verification")
                    if key in outcome.meta}
            completed.update(run_id=run_id, meta=meta)
        if "split" in outcome.meta:
            completed.setdefault("meta", {})["split"] = outcome.meta["split"]
        if "source_metrics" in outcome.meta:
            completed.update(source_metrics=outcome.meta["source_metrics"], source_steps=source_steps(outcome.meta))
        emit(completed)
    return status


def _run(args: argparse.Namespace) -> int:
    args.techniques = Techniques.from_flags(args.tech).with_aliases(index_profile=args.index_profile,
                                                                   protocol=args.protocol, split=args.split)
    selected = args.techniques.for_run(multi_agent=True, qa=args.mode == "qa")
    args.index_profile, args.protocol = selected.index, selected.protocol
    profile = profile_from_args(args)
    key = profile.read_key()
    redact = SecretRedactor(key, base_url=profile.base_url, header_values=profile.headers().values())
    try:
        with ExitStack() as stack:
            stream = sys.stdout
            if args.events != "-":
                path = Path(args.events)
                path.parent.mkdir(parents=True, exist_ok=True)
                stream = stack.enter_context(path.open("w", encoding="utf-8", newline="\n"))
            return _turn(args, key, stream, profile, redact)
    except OSError as exc:
        print(redact.text(f"ases solve: {exc}"), file=sys.stderr)
        return 1
