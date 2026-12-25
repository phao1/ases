"""Projection of the append-only observation history into one bounded prompt."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from ases import tokens
from ases.context import ContextAddress, ContextSegment, ContextSpace, digest, references
from ases.knowledge.address import Address

if TYPE_CHECKING:
    from ases.core.trace import TraceRecorder

CHILDREN = {"ask_region", "consult", "delegate", "sweep", "opening_review"}


@dataclass
class WorkingSet:
    space: ContextSpace = field(default_factory=ContextSpace)
    keys: list[ContextAddress] = field(default_factory=list)
    stale: set[ContextAddress] = field(default_factory=set)
    last: set[int] = field(default_factory=set)
    evictions: int = 0
    answer: str = ""
    prefix: str = ""

    def observe(self, position: int, action: str, text: str, args: dict | None = None,
                *, full: str | None = None) -> ContextSegment:
        if position < len(self.keys):
            return self.space.segments[self.keys[position]]
        args = args or {}
        kind = "agent" if action in CHILDREN else "obs"
        refs = list(references(full or text))
        try:
            if isinstance(symbol := args.get("symbol"), str):
                refs.append(Address("symbol", symbol=symbol))
            if isinstance(path := args.get("file"), str):
                start = args.get("start_line")
                if type(start) is int:
                    refs.append(Address("lines", path, start=start, end=args.get("end_line", start)))
                else:
                    refs.append(Address("file", path))
            if isinstance(value := args.get("address"), str) and not value.startswith("ctx:"):
                refs.append(Address.parse(value))
        except ValueError:
            pass
        segment = self.space.put(kind, str(position), full or text, refs=refs, producer=action or "system",
                                 priority=1 if action == "final_note" else 0)
        self.keys.append(segment.address)
        return segment

    def sync(self, observations: list[str], actions: list[str]) -> None:
        for i in range(len(self.keys), len(observations)):
            self.observe(i, actions[i] if i < len(actions) else "", observations[i])

    def invalidate(self, paths: set[str]) -> None:
        self.stale.update(a for a in self.keys if any(r.path in paths for r in self.space.segments[a].refs))

    def choose(self, limit: int, scratchpad: str, board: str) -> list[int]:
        if not self.space.addressed:
            return list(range(max(0, len(self.keys) - limit), len(self.keys)))
        dependencies = self.space.dependencies("\n".join((scratchpad, board, self.answer)))
        self.space.pinned = ((self.space.pinned & set(self.space.turns))
                             | (dependencies & set(self.keys))) - self.stale
        # A re-used older page must not prevent delivery of the latest tool result.
        if not self.keys:
            return []
        return [*self.space.select(self.keys[:-1], max(0, limit - 1)), len(self.keys) - 1]

    def victim(self, kept: list[int]) -> int | None:
        if not self.space.addressed:
            return 0 if kept else None
        return min((i for i, pos in enumerate(kept) if self.keys[pos] not in self.space.pinned),
                   key=lambda i: self.space.rank(self.keys[kept[i]]), default=None)

    def catalog(self, kept: list[int], budget: int) -> tuple[str, list[ContextAddress]]:
        space = self.space
        if not space.addressed or budget < 60:
            return "", []
        other = [a for a in space.segments if a.kind in {"skill", "memory"}]
        other.extend(space.history_index)
        other.extend(self.keys[i] for i in reversed(kept) if self.keys[i].kind == "agent"
                     or space.segments[self.keys[i]].tokens > 768)
        absent = [a for i, a in enumerate(self.keys) if i not in kept and a not in self.stale]
        summaries = []
        if len(absent) >= 2 and budget >= 140:
            group = absent[-6:]
            key = "obs-" + digest(" ".join(map(str, group)))[:12]
            summary = space.compact(key, group, 64)
            summaries.append(summary.address)
            other.append(summary.address)
        other.extend(absent[-6:])
        if not other:
            return "", []
        text = ('# Earlier context (unverified). Use recall {"address":"ctx:…"} for outline, '
                'add "page":1 for text. Verify evidence against current sources.\n'
                + " ".join(map(str, other)))
        if summaries:
            text += "\n" + space.segments[summaries[0]].content
        rendered = tokens.truncate_to(text, budget) + "\n\n"
        return rendered, [a for a in summaries if str(a) in rendered]

    def recall(self, args: dict, budget: int, trace: TraceRecorder | None) -> str:
        address = str(args.get("address", ""))
        try:
            key = ContextAddress.parse(address)
            segment = self.space.segments[key]
            if (key in self.stale or self.stale.intersection(segment.originals)
                    or key.kind not in {"obs", "agent", "skill", "memory", "summary", "user", "tool"}):
                raise ValueError
            page = args.get("page")
            value = self.space.resolve(address, page=page, budget=min(budget, 128 if page is None else 768))
            hit = "summary" if page is None or key.kind == "summary" else "original"
        except (KeyError, ValueError):
            hit = "miss"
            value = "Unavailable context page. Read the current source instead."
        if trace:
            trace.instant("context.recall", "context", args={"address": address, "hit": hit,
                          "tokens": tokens.estimate(value)}, agent="orchestrator")
        return value

    def finish(self, args: dict, trace: TraceRecorder | None) -> None:
        self.answer = json.dumps(args, ensure_ascii=False)
        if trace is None:
            return
        cited = self.space.dependencies(self.answer) & set(self.keys) - self.stale
        available = {self.keys[i] for i in self.last}
        if self.space.addressed:
            self.space.pinned.update(cited)
        trace.instant("context.evidence", "context", args={
            "evictions": self.evictions, "retrieved": len(self.keys), "cited": sorted(map(str, cited)),
            "retained_citations": len(cited & available), "lost_citations": len(cited - available),
            **self.space.account()}, agent="orchestrator")

    def snapshot(self, info: dict, system: str, repo_map: str, task: str, board: str, pad: str,
                 kept: list[int], obs: list[str], catalog: str, summaries: list[ContextAddress],
                 prefix: str, trace: TraceRecorder) -> None:
        space = self.space
        active = set()
        components = []
        role, marker, definitions = system.partition("\nTools:\n")
        inputs = {"system": ("system", "role", role), "map": ("map", "repository", repo_map),
                  "task": ("user", "task", task), "board": ("board", "claims", board),
                  "scratchpad": ("scratchpad", "notes", pad)}
        for row in info["segments"]:
            if row["kind"] == "observations":
                for item, pos, text in zip(row["items"], kept, obs, strict=True):
                    a = self.keys[pos]
                    segment = space.segments[a]
                    projection = segment
                    if text != segment.content:
                        projection = space.put("summary", f"view-{pos}", text, version=True,
                                               refs=segment.refs, originals=[a])
                    active.add(projection.address)
                    item.update(address=str(projection.address), original=str(a), hash=projection.hash,
                                pinned=a in space.pinned,
                                refs=list(map(str, segment.refs)), lifecycle="resident",
                                truncated=text != segment.content, stale=a in self.stale)
                continue
            kind, key, content = inputs[row["kind"]]
            refs = references(content) if kind in {"board", "scratchpad"} else ()
            segment = space.put(kind, key, content, refs=refs, version=True)
            active.add(segment.address)
            row.update(address=str(segment.address), hash=segment.hash, lifecycle="resident")
            if kind in {"system", "map", "user"}:
                components.append(str(segment.address))
            if kind == "system" and marker:
                tools = space.put("system", "tools", marker + definitions, version=True)
                active.add(tools.address)
                components.append(str(tools.address))
                row["items"] = [segment.metadata(), tools.metadata()]
                row["definitions"] = []
                for match in re.finditer(r"(?m)^- (\w+) .*", definitions):
                    tool = space.put("tool", match[1], match[0], version=True)
                    row["definitions"].append(str(tool.address))
            if kind == "user" and space.turns:
                row["items"] = [space.segments[a].metadata() for a in space.turns]
                # The aggregate task string is the wire rendering of the turn segments.
                active.remove(segment.address)
                active.update(space.turns)
        if catalog:
            listing = space.put("summary", "catalog", catalog, version=True, originals=summaries)
            active.add(listing.address)
            info["segments"].insert(-1, {**listing.metadata(), "kept": True})
            info["total_tokens"] += listing.tokens
        fingerprint = str(ContextAddress("cache", digest(system + "\0" + prefix)))
        info["stable_prefix"] = {"address": fingerprint, "components": components,
                                 "tokens": tokens.estimate(system) + tokens.estimate(prefix),
                                 "reused": fingerprint == self.prefix}
        self.prefix = fingerprint
        space.resident = active
        before = self.last
        self.last = set(kept)
        self.evictions += len(before - self.last)
        trace.instant("context.working_set", "context", args={
            **space.account(), "policy": "addressed" if space.addressed else "fifo",
            "observations": kept, "evictions": self.evictions,
            "restored": sorted(i for i in self.last - before if i < max(before, default=0)),
            "summaries": [space.segments[a].metadata() for a in summaries]}, agent="orchestrator")
