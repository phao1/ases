"""Depth-one Recursive Language Model harness for repository QA."""

from __future__ import annotations

import json
import math
import re
import time
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from itertools import islice
from threading import Event
from typing import Literal, TypedDict

from ases import tokens
from ases.agents.isolation import Isolation
from ases.agents.rlm_driver import MAX_ANSWER_CHARS, MAX_FRAME_BYTES
from ases.agents.rlm_repl import (POLL_S, Backend, DockerRepl, LocalRepl, ReplError, ReplSession,
                                  ReplTimeout, open_repl, time_left)
from ases.gateway.client import BudgetExhausted, ContextOverflow, LLMClient, LLMError, ProxyClient, ReplyTruncated

_CHAT_MARGIN = 200
_PATH_TOKENS = 512
_BATCH_WORKERS = 4
_TRUNCATED = "\n[...stdout truncated]"
FINAL_STEP_NOTE = "\n\nThis is your last step. Answer now with FINAL(...) or FINAL_VAR(...)."
_ACTIONS = re.compile(
    r"^[ \t]*(?P<fence>`{3,})(?P<language>[^\n`]*)\n(?P<code>.*?)^[ \t]*(?P=fence)[ \t]*(?:\r?\n|\Z)"
    r"|^[ \t]*(?P<tag>FINAL(?:_VAR)?)\((?P<answer>.*)\)\s*\Z", re.MULTILINE | re.DOTALL,
)
_ANSWER_LINE = re.compile(r"^[ \t]*[`*_]*ANSWER[ \t]*=", re.MULTILINE)


@dataclass(frozen=True)
class RLMConfig:
    max_iterations: int = 30
    observation_tokens: int = 4000
    execution_timeout_s: float = 60
    timeout_s: float = 600
    batch: bool = False

    def __post_init__(self) -> None:
        counts = (self.max_iterations, self.observation_tokens)
        timeouts = (self.execution_timeout_s, self.timeout_s)
        if (any(type(limit) is not int or limit < 1 for limit in counts)
                or any(not math.isfinite(limit) or limit <= 0 for limit in timeouts)):
            raise ValueError("RLM limits must be positive and finite")


class TraceStep(TypedDict):
    step: int
    action: Literal["repl", "final"]
    code: str
    sub_calls: int
    stdout_chars: int


@dataclass
class RLMResult:
    answer_text: str
    trace: list[TraceStep]
    error: str = ""


def _initial_prompt(question: str, context: dict[str, str], window: int, budget: int, *,
                    batch: bool) -> tuple[str, str, dict]:
    paths: list[str] = []
    info = {"num_files": len(context), "total_chars": sum(map(len, context.values())),
            "total_tokens": sum(map(tokens.estimate, context.values())), "paths": paths}
    system = (
        "Answer the question by inspecting context in a persistent Python REPL. "
        f"`context` is a dict[str, str] of relative paths to source text with {info['num_files']} files, "
        f"{info['total_chars']} characters and about {info['total_tokens']} tokens. "
        "`context_info` holds these counts and a sample of paths. Analyze the source as text without executing it.\n\n"
        "Send Python in fenced ```repl blocks. Variables persist between blocks and turns. Use print() "
        "to see results. Output is truncated, so preview small slices and store larger results in variables. "
        "For example, find relevant files with `[p for p, src in context.items() if term in src]`. "
        "For questions covering the repository, split it into related chunks and accumulate findings.\n\n"
        "Call `llm_query(prompt)` to ask a separate model call about a chunk. Include the relevant question "
        f"and source in the prompt. Each call shares your {window}-token input-plus-output window. "
        "If a query exceeds the window, split its input and try again. Combine related snippets to conserve calls.\n\n"
        "Finish outside code blocks with FINAL(your answer) or FINAL_VAR(name) to return a REPL variable. "
        "Use the answer format requested in the question."
    )
    if batch:
        system += "\n`llm_query_batch(prompts)` also accepts a list of prompts and returns answers in input order."

    def user_message() -> str:
        return f"{question}\n\nContext metadata\n{json.dumps(info, ensure_ascii=False)}"

    user = user_message()
    system_tokens = tokens.estimate(system)
    if system_tokens + tokens.estimate(user + FINAL_STEP_NOTE) > budget:
        raise ReplError("RLM task and instructions exceed the context window")
    for path in islice(sorted(context), 20):
        paths.append(path)
        candidate = user_message()
        if (tokens.estimate(json.dumps(paths, ensure_ascii=False)) > _PATH_TOKENS
                or system_tokens + tokens.estimate(candidate + FINAL_STEP_NOTE) > budget):
            paths.pop()
            break
        user = candidate
    return system, user, info


def _compose(system: str, user: str, history: list[tuple[str, str]], budget: int, *, last: bool) -> list[dict]:
    """Keep the question and metadata fixed and drop the oldest REPL turns first."""
    fixed = [{"role": "system", "content": system}, {"role": "user", "content": user}]
    note = FINAL_STEP_NOTE if last else ""
    for start in range(len(history) + 1):
        messages = fixed + [message for reply, observation in history[start:] for message in (
            {"role": "assistant", "content": reply}, {"role": "user", "content": observation},
        )]
        messages[-1] = {"role": "user", "content": messages[-1]["content"] + note}
        used = sum(tokens.estimate(message["content"]) for message in messages)
        if used <= budget:
            return messages
        if start == len(history) - 1:
            # Preserve a prefix of the latest output if the latest code still fits.
            room = budget - sum(tokens.estimate(message["content"]) for message in messages[:-1])
            output = tokens.truncate_to(history[-1][1], room - tokens.estimate(note))
            if output:
                messages[-1]["content"] = output + note
                return messages
    raise ReplError("RLM task and instructions exceed the context window")


@dataclass(frozen=True)
class _Model:
    llm: LLMClient
    pool: ThreadPoolExecutor
    run_id: str
    window: int
    max_output: int
    cancelled: Event | None

    def _chat(self, messages: list[dict], run_id: str, max_tokens: int, deadline: float) -> str:
        remaining = time_left(deadline, self.cancelled)
        llm = self.llm
        if type(llm) is ProxyClient and remaining < llm.timeout_s:
            llm = ProxyClient(model=llm.model, port=llm.port, timeout_s=remaining)
        return llm.chat(messages, run_id=run_id, window=self.window, max_tokens=max_tokens).text

    def _result(self, future: Future[str], deadline: float) -> str:
        while not future.done():
            wait((future,), timeout=min(POLL_S, time_left(deadline, self.cancelled)))
        time_left(deadline, self.cancelled)
        return future.result()

    def root(self, messages: list[dict], *, last: bool, deadline: float) -> str:
        while True:
            future = self.pool.submit(self._chat, messages, self.run_id, self.max_output, deadline)
            try:
                return self._result(future, deadline)
            except ContextOverflow:
                if len(messages) == 2:
                    raise ReplError("RLM fixed prompt was rejected by the context window") from None
                messages = messages[:2] + messages[4:]
                if len(messages) == 2 and last:
                    messages[-1] = {"role": "user", "content": messages[-1]["content"] + FINAL_STEP_NOTE}

    def _sub(self, prompt: str, deadline: float) -> str:
        # Reserve room for output where the estimate allows it. Leave rejection to the
        # gateway, which can use the provider's actual usage and records rejected calls.
        max_tokens = min(self.max_output, max(1, self.window - tokens.estimate(prompt) - 32))
        try:
            return self._chat([{"role": "user", "content": prompt}], f"{self.run_id}.sub", max_tokens, deadline)
        except ContextOverflow:
            return f"llm_query error: context window exceeded ({self.window} tokens). Split the prompt and retry."
        except ReplyTruncated as exc:
            return f"llm_query error: {exc}"
        except (LLMError, OSError):
            return "llm_query error: model request failed."

    def query(self, prompts: list[str], deadline: float) -> list[str]:
        pending = [self.pool.submit(self._sub, prompt, deadline) for prompt in prompts]
        return [self._result(future, deadline) for future in pending]


@dataclass(frozen=True)
class RLMRunner:
    cfg: RLMConfig = field(default_factory=RLMConfig)
    repl: Backend = field(default_factory=DockerRepl)

    def run(self, context: dict[str, str], question: str, *, llm: LLMClient, run_id: str, window: int,
            answer_line: bool = True, cancelled: Event | None = None,
            on_event: Callable[[dict], None] | None = None) -> RLMResult:
        deadline = time.monotonic() + self.cfg.timeout_s
        max_output = min(1500, max(1, window // 5))
        budget = window - max_output - _CHAT_MARGIN
        trace: list[TraceStep] = []
        calls = ThreadPoolExecutor(max_workers=_BATCH_WORKERS if self.cfg.batch else 1)
        model = _Model(llm, calls, run_id, window, max_output, cancelled)
        history: list[tuple[str, str]] = []
        try:
            time_left(deadline, cancelled)
            system, user, info = _initial_prompt(question, context, window, budget, batch=self.cfg.batch)
            with open_repl(self.repl, context, info, batch=self.cfg.batch, deadline=deadline,
                           cancelled=cancelled) as repl:
                for step in range(1, self.cfg.max_iterations + 1):
                    last = step == self.cfg.max_iterations
                    messages = _compose(system, user, history, budget, last=last)
                    reply = model.root(messages, last=last, deadline=deadline)
                    entry = TraceStep(step=step, action="repl", code="", sub_calls=0, stdout_chars=0)
                    trace.append(entry)
                    answer, observation = self._turn(reply, repl, model, entry, deadline)
                    if on_event is not None:
                        on_event({"kind": entry["action"], "detail": entry["code"] or entry["action"]})
                    if answer is not None:
                        if answer_line:
                            answer = answer.strip()
                            if not _ANSWER_LINE.search(answer):
                                answer = f"ANSWER={answer}"
                        return RLMResult(answer, trace)
                    history.append((reply, observation))
            return RLMResult("", trace, "RLM iteration limit reached")
        except ReplError as exc:
            return RLMResult("", trace, str(exc))
        except BudgetExhausted:
            return RLMResult("", trace, "budget exhausted")
        except ReplyTruncated as exc:
            return RLMResult("", trace, str(exc))
        except (LLMError, OSError):
            return RLMResult("", trace, "RLM model request failed")
        finally:
            # Already admitted HTTP requests remain metered even if the sandbox is gone.
            calls.shutdown(wait=False, cancel_futures=True)

    def _turn(self, reply: str, repl: ReplSession, model: _Model, entry: TraceStep,
              deadline: float) -> tuple[str | None, str]:
        actions = list(_ACTIONS.finditer(reply))
        blocks = [m["code"] for m in actions if m["language"] is not None and m["language"].strip() == "repl"]
        final = next((m for m in actions if m["tag"] is not None), None)
        entry["code"] = "\n".join(blocks)[:600]
        parts: list[str] = []
        output_limit = min(MAX_FRAME_BYTES // 12, math.ceil(self.cfg.observation_tokens * tokens.CHARS_PER_TOKEN))

        def query(prompts: list[str], until: float) -> list[str]:
            entry["sub_calls"] += len(prompts)
            return model.query(prompts, until)

        def request(command: dict) -> dict:
            nonlocal output_limit
            until = min(deadline, time.monotonic() + self.cfg.execution_timeout_s)
            try:
                response = repl.request({**command, "output_limit": output_limit}, query, until)
            except ReplTimeout:
                if until < deadline:
                    raise ReplTimeout("RLM REPL execution timed out") from None
                raise
            output, chars = response.get("stdout"), response.get("stdout_chars")
            if not isinstance(output, str) or len(output) > output_limit or type(chars) is not int or chars < len(output):
                raise ReplError("Invalid RLM REPL output")
            parts.append(output)
            output_limit -= len(output)
            entry["stdout_chars"] += chars
            return response

        for block in blocks:
            request({"op": "exec", "code": block})
        error = ""
        if final is not None:
            answer: str | None = final["answer"]
            if final["tag"] == "FINAL_VAR":
                name = answer.strip()
                if len(name) >= 2 and name[0] in "\"'" and name[-1] == name[0]:
                    name = name[1:-1]
                if name.isidentifier():
                    response = request({"op": "value", "name": name})
                    answer = response.get("answer")
                    error = response.get("error") or ""
                    if (answer is not None and (not isinstance(answer, str) or len(answer) > MAX_ANSWER_CHARS)
                            or not isinstance(error, str)):
                        raise ReplError("Invalid RLM REPL answer")
                else:
                    answer, error = None, "FINAL_VAR expects a variable name."
            if answer is not None:
                entry["action"] = "final"
                return answer, ""

        stdout = "".join(parts)
        if entry["stdout_chars"] > len(stdout):
            stdout += _TRUNCATED
        if not blocks and final is None:
            error = "Use a fenced repl block, FINAL(...), or FINAL_VAR(...)."
        output = (f"{error}\n" if error else "") + (stdout or "(no output)")
        label = f"REPL output ({entry['stdout_chars']} characters)\n"
        return None, label + tokens.truncate_to(output, self.cfg.observation_tokens, marker=_TRUNCATED)


def configured_runner(*, local: bool, batch: bool, isolation: Isolation | None = None) -> RLMRunner:
    return RLMRunner(RLMConfig(batch=batch), LocalRepl(isolation) if local else DockerRepl())
