"""Observe complete BOARD rows in successfully delivered QA prompts in a single-run child."""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from unittest.mock import patch

from ases.core import orchestrator
from ases.core.blackboard import _row
from ases.core.protocol_run import ProtocolRun
from ases.gateway.client import ReplyTruncated


@contextmanager
def capture() -> Iterator[list[dict]]:
    """Observe, never rewrite. An evicted row, a mere name or a failed chat earns no receipt."""
    compose, deliver, solve = orchestrator._compose, ProtocolRun.delivered, orchestrator._solve_qa
    loop: orchestrator.LoopState | None = None
    pending: dict[int, list[dict]] = {}
    receipts: list[dict] = []

    def fitted(system, repo_map, st, *args, **kwargs) -> list[dict]:
        nonlocal loop
        loop = st
        messages = compose(system, repo_map, st, *args, **kwargs)
        context, view = kwargs.get("context"), kwargs.get("view")
        if context is not None and view is not None:
            text = messages[-1]["content"].partition("\n\n# SCRATCHPAD (yours, from last turn)\n")[0]
            rows = set(text.rpartition("\n# BOARD\n")[2].splitlines())
            pending[id(view)] = [
                dict(id=e.id, author=e.author, step=e.step, version=e.version, item=e.item,
                     basis=e.basis, status=e.status, polarity=e.polarity, addresses=list(e.addresses))
                for e in context.board.entries.values()
                if e.author.startswith("expert:") and e.item and e.addresses
                and e.handoff("retained") in view.board_claims and _row(e) in rows
            ]
        return messages

    def delivered(self, view, step, ts, *, graph=None) -> None:
        deliver(self, view, step, ts, graph=graph)
        receipts.append(dict(step=step, entries=pending.pop(id(view))))

    def measured(*args, **kwargs) -> orchestrator.SolveOutcome:
        nonlocal loop
        loop = None
        try:
            return solve(*args, **kwargs)
        except ReplyTruncated as exc:
            # Let solve_qa and solve attach their actual index and technique metadata.
            # No invented action, answer or delivery for the interrupted turn.
            if loop is None:
                raise
            terminal = dict(code="reply_truncated", reasoning_only=exc.reasoning_only,
                            has_tool_call=exc.has_tool_call, output_tokens=exc.output_tokens)
            return orchestrator.SolveOutcome("", dict(error=repr(exc), steps=loop.steps,
                                                       trace=list(loop.trace), terminal=terminal))

    with (patch.object(orchestrator, "_compose", fitted), patch.object(ProtocolRun, "delivered", delivered),
          patch.object(orchestrator, "_solve_qa", measured)):
        yield receipts
