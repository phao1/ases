"""Adjudicate conflicts and enforce source checks before publishing a v2 answer."""

from __future__ import annotations

import json
import re
import unicodedata
from collections import defaultdict
from dataclasses import dataclass, field
from hashlib import sha256

from ases import tokens
from ases.core.blackboard import Blackboard, Dependency, Entry, item_key
from ases.core.handoff_context import citations
from ases.core.item_proof import VERIFY_ITEM, item_blocks, proof_address
from ases.core.messages import Claim
from ases.core.review_source import ReviewSource, excerpt, fitting
from ases.core.source_blocks import Block, Sources, chunks, loaded_spans
from ases.core.tools import calc
from ases.knowledge.address import Address

AUDIT_TYPES = frozenset({"T6", "T7", "R6"})
_ADJUDICATE = """Independently adjudicate the two claims using the original sources below.
Decide which claim is supported, whether both are wrong, or whether the evidence is insufficient.
Return JSON {"verdict":"X|Y|both-wrong|undecidable", "quote":"one verbatim source line or excerpt"}.
Give a quote that supports the decision. If the supplied source cannot settle it, use undecidable."""
_VERIFY = """Verify this single proposed audit item against the rule in the question and its primary source.
Return JSON {"verdict":"verified|refuted|undecidable", "quote":"one verbatim source line or excerpt"}.
Use verified if the item belongs in the requested list, refuted if it does not, or undecidable if
the source is insufficient. Quote the original source that establishes the verdict."""
_RECHECK = """You are the orchestrator. Before finalizing, directly read the primary source below to
reconsider the proposed answer. Use it to correct the result and cite the source in the derivation.
Return JSON {"value":..., "derivation":"..."}. For integer arithmetic you may supply an "expression"
using +, -, *, //, %, max, min, abs for the harness to evaluate exactly. Use null if still unsupported."""


def _mentions(text: str, value: str) -> bool:
    return bool(value and re.search(rf"(?<![\w/%.-]){re.escape(value)}(?![\w/%-]|\.[\w])", text))


def address_refs(text: str, explicit: object) -> list[str]:
    values = [explicit] if isinstance(explicit, str) else explicit if isinstance(explicit, list) else []
    names = []
    for value in [*values, *re.split(r"[\s`'\"\[\]{},;]+", text)]:
        if not isinstance(value, str):
            continue
        # Prose tokens may have sentence punctuation. Explicit evidence can be any canonical address.
        for raw in (value, value.rstrip(").:")):
            try:
                address = Address.parse(raw)
            except ValueError:
                continue
            if address.kind != "file" or value in values:
                names.append(str(address))
                break
    for address in citations(text + "\n" + "\n".join(value for value in values if isinstance(value, str))):
        if address.location.startswith("symbol:"):
            names.append(str(Address("symbol", symbol=address.location.removeprefix("symbol:"))))
        elif address.start is not None and address.end is not None and address.start <= address.end:
            try:
                names.append(str(Address("lines", address.location, start=address.start, end=address.end)))
            except ValueError:
                pass
    return list(dict.fromkeys(names))


def _statements(entries: tuple[Entry, Entry]) -> str:
    claims = []
    for label, entry in zip("XY", entries, strict=True):
        body = {"claim": entry.claim, "addresses": sorted(entry.addresses)}
        if entry.polarity:
            body.update(item=entry.item, polarity=entry.polarity)
        claims.append(f"Claim {label}: {json.dumps(body, ensure_ascii=False)}")
    return "\n".join(claims) + "\n\nSources\n"


def _priority(entry: Entry) -> tuple[int, bool]:
    return ("low", "medium", "high").index(entry.confidence), entry.basis == "read"


@dataclass(frozen=True, slots=True)
class Disputes:
    pairs: tuple[tuple[str, str], ...] = ()
    unresolved: tuple[tuple[str, str], ...] = ()
    proofs: tuple[Block, ...] = ()

    @property
    def counts(self) -> dict[str, int]:
        return {"found": len(self.pairs), "resolved": len(self.pairs) - len(self.unresolved),
                "undecided": len(self.unresolved)}


@dataclass(frozen=True, slots=True)
class VerifiedItems:
    items: list[str]
    unverified: list[str]
    dropped: list[str]
    checked: int
    proof_stats: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class AnswerReview:
    board: Blackboard
    source: ReviewSource
    question: str
    bind_items: bool = False

    def _key(self, item: str) -> str:
        return item_key(item, self.source.reader.graph)

    def _relevant(self, value: object, derivation: str, evidence: object,
                  items: list[str] | None) -> tuple[tuple[str, str], ...]:
        if not self.board.conflicts:
            return ()
        text = f"{value}\n{derivation}"
        folded = unicodedata.normalize("NFKC", f"{text}\n{evidence}").casefold()
        keys = set(map(self._key, items or []))
        cited = [Dependency.from_address(address, self.source.reader) for address in address_refs(text, evidence)]
        relevant = set()
        for entry_id in dict.fromkeys(entry_id for pair in self.board.conflicts for entry_id in pair):
            entry = self.board.entries[entry_id]
            key = self._key(entry.item)
            if (key and (key in keys or _mentions(folded, key) or _mentions(folded, entry.item.casefold()))
                    or _mentions(folded, entry_id)
                    or any(_mentions(text, address) for address in entry.addresses)
                    or self.board.cites(entry_id, cited)):
                relevant.add(entry_id)
        return tuple(pair for pair in self.board.conflicts if relevant.intersection(pair))

    def adjudicate(self, value: object, derivation: str, evidence: object,
                   items: list[str] | None) -> Disputes:
        pairs = self._relevant(value, derivation, evidence, items)
        reserve = int(items is None)
        proofs = []
        for pair in pairs:
            if pair not in self.board.conflicts:
                continue
            if not self.source.calls.remaining(reserve):
                self._handoff("adjudicate", pair, "undecidable")
                continue
            a, b = (self.board.entries[key] for key in pair)
            seed = json.dumps([pair, a.claim, b.claim, a.addresses, b.addresses])
            sides = (b, a) if sha256(seed.encode()).digest()[0] & 1 else (a, b)
            sources = Sources.read(self.source.reader, sorted(set(a.addresses + b.addresses)))
            prompt = _statements(sides)
            evidence_room = self.source.room(_ADJUDICATE, prompt)
            primary = self.source.gather(sources, prompt, evidence_room, reserve=reserve + 1)
            verdict = "undecidable"
            for order in (sides, sides[::-1]):
                prompt = _statements(order)
                blocks = fitting(primary.blocks, self.source.room(_ADJUDICATE, prompt))
                if not blocks:
                    break
                data, called = self.source.ask(_ADJUDICATE, prompt, blocks, "adjudicate", reserve=reserve)
                if not called:
                    break
                decision = data.get("verdict")
                quote = data.get("quote")
                proof = excerpt(quote, blocks)
                if (decision not in ("X", "Y", "both-wrong") or proof is None
                        or not all(self.board.can_review(entry.id, primary.read) for entry in order)):
                    continue
                winner = order["XY".index(decision)].id if decision in ("X", "Y") else None
                reason = f"Adjudication proof at {proof.address}: {quote.strip()}"
                for entry in order:
                    self.board.review(entry.id, "verified" if entry.id == winner else "refuted", reason,
                                      primary.read, step=self.source.step)
                verdict = None
                proofs.append(proof)
                break
            self._handoff("adjudicate", pair, verdict)
        unresolved = tuple(pair for pair in pairs if pair in self.board.conflicts)
        return Disputes(pairs, unresolved, tuple(proofs))

    def disputed_items(self, pairs: tuple[tuple[str, str], ...]) -> list[str]:
        return list(dict.fromkeys(self.board.entries[entry_id].item or entry_id
                                  for pair in pairs for entry_id in pair))

    def _handoff(self, role: str, ids: tuple[str, ...], verdict: str | None = None) -> None:
        recorder = self.source.recorder
        if recorder is not None:
            recorder.record("claim", step=self.source.step, src=role, dst="orchestrator",
                            call_run_id=f"{self.source.run_id}.{role}",
                            claims=(self.board.entries[entry_id].handoff(verdict) for entry_id in ids))

    def _item_sources(self, item: str, entries: list[Entry]) -> tuple[tuple[Block, ...], Entry | None]:
        ordered = sorted(entries, key=_priority, reverse=True)
        room = self.source.room(_VERIFY, self._verification_prompt(item, ordered))
        for entry in ordered:
            sources = Sources.read(self.source.reader, entry.addresses)
            if blocks := sources.fit(room, complete=True):
                return blocks, entry
        graph = self.source.reader.graph
        try:
            addressed = Address.parse(item)
        except ValueError:
            addressed = None
        if addressed is not None and addressed.kind in {"key", "api", "table", "log", "heading", "lines"}:
            address = str(addressed)
        elif graph is not None:
            name = item.removeprefix("sym:")
            matches = [ident for ident in graph.resolve(name) if self._key(ident) == self._key(item)]
            direct = graph.definition(name)
            symbol = direct.id if direct is not None else matches[0] if len(matches) == 1 else None
            address = str(Address("symbol", symbol=symbol)) if symbol else ""
        else:
            address = ""
        sources = Sources.read(self.source.reader, (address,) if address else ())
        return sources.fit(room, complete=True), None

    def _verification_prompt(self, item: str, entries: list[Entry]) -> str:
        rules = list(dict.fromkeys(rule for entry in entries for rule in entry.rule_ids))
        return f"Question and rule\n{self.question}\n\nItem\n{item}\nRule IDs: {', '.join(rules)}\n\nSources\n"

    def check_items(self, items: list[str], conflicts: Disputes, *, verify: bool) -> VerifiedItems:
        entries = defaultdict(list)
        for entry in self.board.entries.values():
            if entry.item and entry.status != "stale":
                entries[self._key(entry.item)].append(entry)
        keys = {item: self._key(item) for item in dict.fromkeys(items)}
        disputed = set(map(self._key, self.disputed_items(conflicts.unresolved)))
        adjudicated = {entry_id for pair in conflicts.pairs for entry_id in pair}
        dropped, checked, pending = set(), 0, []
        for key in dict.fromkeys(keys.values()):
            support = [entry for entry in entries[key] if entry.polarity != "negative"]
            active = [entry for entry in support if entry.status != "refuted"]
            negative = [entry for entry in entries[key] if entry.status == "verified" and entry.polarity == "negative"]
            if key in disputed or (negative and (verify or any(entry.id in adjudicated for entry in negative))):
                dropped.add(key)
            elif any(entry.status == "verified" for entry in active):
                continue
            elif support and not active and (verify or any(entry.id in adjudicated for entry in support)):
                dropped.add(key)
            elif verify:
                pending.append((key, active))

        first_name = {}
        for name, key in keys.items():
            first_name.setdefault(key, name)
        stats = {"pending": len(pending), "no_target": 0, "invalid_proof": 0, "accepted": 0,
                 "refuted": 0, "undecided": 0, "not_called": len(pending)} if self.bind_items else {}
        for key, active in sorted(pending, key=lambda pair: max(map(_priority, pair[1]), default=(-1, False))):
            if not self.source.calls.remaining():
                break
            name = first_name[key]
            prompt = self._verification_prompt(name, active)
            bound = False
            if self.bind_items:
                witnesses = (e.addresses for e in sorted(active, key=_priority, reverse=True))
                blocks = item_blocks(self.source.reader, name, witnesses, self.source.room(VERIFY_ITEM, prompt))
                if blocks:
                    bound = True
                    # Bind the verdict to a fresh declaration-backed claim. Do not
                    # promote an unrelated witness just because its item name matched.
                    entry = None
                else:
                    # A missing or oversized declaration must not silently disable
                    # review. Use the control source-check path for this item only.
                    blocks, entry = self._item_sources(name, active)
                if not blocks:
                    stats["no_target"] += 1
                    stats["not_called"] -= 1
                    continue
            else:
                blocks, entry = self._item_sources(name, active)
                if not blocks:
                    continue
            system = VERIFY_ITEM if bound else _VERIFY
            data, called = self.source.ask(system, prompt, blocks, "verify", reserve=0)
            checked += called
            status = data.get("verdict")
            if self.bind_items:
                if not called:
                    continue
                stats["not_called"] -= 1
                if status not in ("verified", "refuted"):
                    stats["undecided"] += 1
                    continue
                if bound:
                    address = proof_address(blocks[0], data.get("line"), data.get("quote"))
                else:
                    proof = excerpt(data.get("quote"), blocks)
                    address = proof.address if proof is not None else None
                if address is None:
                    stats["invalid_proof"] += 1
                    continue
                stats["accepted" if status == "verified" else "refuted"] += 1
            else:
                proof = excerpt(data.get("quote"), blocks)
                if status not in ("verified", "refuted") or proof is None:
                    continue
                address = proof.address
            read = loaded_spans(blocks)
            if entry is None:
                entry = self.board.add(Claim("auto", f"{name} belongs in the answer", [block.address for block in blocks],
                                             "medium", "read", name, "positive"), self.source.reader,
                                       author="orchestrator", step=self.source.step)
            reason = f"Item verification at {address}: {data['quote'].strip()}"
            self.board.review(entry.id, status, reason, read, step=self.source.step)
            self._handoff("verify", (entry.id,))
            if status == "refuted":
                dropped.add(key)

        kept = [item for item in items if keys[item] not in dropped]
        unverified = self.board.unverified(kept, self.source.reader.graph)
        return VerifiedItems(kept, unverified, [item for item, key in keys.items() if key in dropped], checked, stats)

    def reread(self, disputes: Disputes, value: object, derivation: str) -> tuple[object, str]:
        claims = [self.board.entries[entry_id] for entry_id in dict.fromkeys(
            entry_id for pair in disputes.pairs for entry_id in pair)]
        addresses = sorted({address for entry in claims for address in entry.addresses})
        proof_addresses = [proof.address for proof in disputes.proofs]
        original = Sources.read(self.source.reader, [*proof_addresses, *addresses])
        output = min(1500, max(1, self.source.window // 5))
        base = f"Question\n{self.question}\n\nProposed answer\n"
        suffix = "\n\nPrimary source\n"
        room = self.source.room(_RECHECK, base + suffix, output=output)
        records = "\n".join(f"{entry.status}: {entry.claim}" for entry in claims)
        details = f"{value}\n{derivation}\n\nAdjudication records\n{records}"
        prompt = base + tokens.truncate_to(details, room // 4) + suffix
        room = self.source.room(_RECHECK, prompt, output=output)
        full = original.fit(room)
        if not full:
            full = fitting(disputes.proofs, room) or next(chunks(original, self.source.reader, room), ())
        data, _ = self.source.ask(_RECHECK, prompt, full, "recheck", reserve=0, output=output) if full else ({}, False)
        if isinstance(expr := data.get("expression"), str) and (result := calc(expr)).startswith(expr.strip() + " = "):
            data["value"] = int(result.rpartition(" = ")[2])
        reasoning = data.get("derivation")
        return data.get("value"), reasoning if isinstance(reasoning, str) else ""
