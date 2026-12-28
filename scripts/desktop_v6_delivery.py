"""Observe complete BOARD rows in successfully delivered QA prompts in a single-run child."""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from unittest.mock import patch

from ases.core import orchestrator
from ases.core.blackboard import _row
from ases.core.protocol_run import ProtocolRun


@contextmanager
def capture() -> Iterator[list[dict]]:
    """Observe, never rewrite. An evicted row, a mere name or a failed chat earns no receipt."""
    compose, deliver = orchestrator._compose, ProtocolRun.delivered
    pending: dict[int, list[dict]] = {}
    receipts: list[dict] = []

    def fitted(*args, **kwargs) -> list[dict]:
        messages = compose(*args, **kwargs)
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

    with patch.object(orchestrator, "_compose", fitted), patch.object(ProtocolRun, "delivered", delivered):
        yield receipts
