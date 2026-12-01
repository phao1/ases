"""Region experts: a read-only helper that holds one whole region in context and answers a question.

The orchestrator uses experts when it does not know *where* something is, or wants a region-level
explanation. Experts must cite file:line evidence; the orchestrator is instructed to verify
critical facts with `read_symbol` (experts contribute analysis, never writes).
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING

from ases import tokens
from ases.gateway.client import ContextOverflow, LLMClient

if TYPE_CHECKING:  # pragma: no cover
    from ases.core.orchestrator import Index

EXPERT_OUTPUT = 1200

SYSTEM = """You are a region expert in a code-analysis system. You are given the complete source of
one region (a few files) of a larger Python repository, and one question. Answer only from this
source. Cite evidence as file:line. If the answer depends on code outside your region, say exactly
which symbol (module.function) must be read next.
Reply with one JSON object: {"answer": "...", "evidence": ["file:line", ...],
"outside_dependencies": ["pkg.module.func", ...]}"""


def _numbered(path: Path, rel: str) -> str:
    lines = path.read_text(errors="replace").splitlines()
    return f"### {rel}\n" + "\n".join(f"{i + 1:4d}| {line}" for i, line in enumerate(lines))


def ask_region(idx: "Index", workdir: Path, region_id: str, question: str, *, llm: LLMClient,
               run_id: str, window: int) -> str:
    region = next((r for r in idx.regions if r.id == region_id), None)
    if region is None:
        known = ", ".join(r.id for r in idx.regions)
        return f"Unknown region {region_id!r}. Known regions: {known}"
    budget = window - EXPERT_OUTPUT - tokens.estimate(SYSTEM) - tokens.estimate(question) - 300
    parts, used, skipped = [], 0, []
    for rel in region.files:
        text = _numbered(workdir / rel, rel)
        cost = tokens.estimate(text)
        if used + cost > budget:
            skipped.append(rel)
            continue
        parts.append(text)
        used += cost
    user = "\n\n".join(parts) + f"\n\n# Question\n{question}"
    if skipped:
        user += f"\n\n(Files not shown due to size: {', '.join(skipped)})"
    try:
        res = llm.chat([{"role": "system", "content": SYSTEM}, {"role": "user", "content": user}],
                       run_id=run_id, window=window, max_tokens=EXPERT_OUTPUT, json_mode=True)
    except ContextOverflow:
        return f"Expert for {region_id} failed: region too large for the window."
    try:
        data = json.loads(res.text)
        ev = ", ".join(map(str, data.get("evidence", [])))
        dep = ", ".join(map(str, data.get("outside_dependencies", [])))
        return (f"Expert {region_id} answer: {data.get('answer', '')}\nEvidence: {ev or '(none)'}\n"
                f"Outside dependencies: {dep or '(none)'}\n(Verify critical facts with read_symbol.)")
    except (json.JSONDecodeError, AttributeError):
        return f"Expert {region_id} (unstructured): {tokens.truncate_to(res.text, 800)}"
