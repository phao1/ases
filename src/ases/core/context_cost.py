"""Project one request's measured totals onto a segment manifest without re-billing it."""

from ases import tokens
from ases.context import ContextAddress, digest


def _allocate(items: list[dict], total: int, cost: float, cache: int = 0) -> list[dict]:
    if not items or not sum(item["tokens"] for item in items):
        items = [{"address": None, "tokens": 1}]
    weight = sum(item["tokens"] for item in items)
    sent = cumulative = 0
    rows = []
    for item in items:
        cumulative += item["tokens"]
        end = total * cumulative // weight
        rows.append({"address": item.get("address"), "tokens": end - sent,
                     "cache_hit": max(0, min(end, cache) - sent),
                     "cost_usd": cost * item["tokens"] / weight})
        sent = end
    return rows


def attribute(entry: dict, messages: list[dict], segments: list[dict]) -> dict:
    manifest = entry["context"]
    inputs = [part for segment in segments for part in segment.get("items", [segment])]
    if not inputs:
        for index, message in enumerate(messages):
            text = str(message.get("content", ""))
            kind = "system" if message.get("role") == "system" else "user"
            inputs.append({"address": str(ContextAddress(kind, f"{index}@{digest(text)[:16]}")),
                           "tokens": tokens.estimate(text)})
    inputs.extend(manifest["tools"])
    chunks = list(manifest["chunks"])
    hidden = manifest["reported_reasoning_tokens"] - sum(c["tokens"] for c in chunks if c["kind"] == "think")
    if hidden > 0:
        chunks.append({"address": None, "tokens": hidden})
    output = manifest["output_cost_usd"]
    return {"method": "estimated_by_token_weight", "usage_estimated": bool(entry.get("usage_estimated")),
            "cost_estimated": bool(entry.get("cost_estimated")),
            "input": _allocate(inputs, entry["prompt_tokens"], entry["cost_usd"] - output, entry["cache_hit"]),
            "output": _allocate(chunks, entry["completion_tokens"], output)}
