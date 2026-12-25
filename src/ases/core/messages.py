"""The opt-in protocol for messages between model contexts."""

from __future__ import annotations

import json
import unicodedata
from dataclasses import asdict, dataclass, field
from typing import Literal

from ases import tokens
from ases.knowledge.address import Address

ProtocolVersion = Literal["v1", "v2"]
PROTOCOLS = ("v1", "v2")
Confidence = Literal["high", "medium", "low"]
Basis = Literal["read", "inferred"]
Polarity = Literal["positive", "negative"]
MessageKind = Literal["finding", "answer", "request", "refute"]
_CONFIDENCE = ("high", "medium", "low")
_KINDS = ("finding", "answer", "request", "refute")


def normalize_item(value: str) -> str:
    bare = unicodedata.normalize("NFKC", value).casefold().strip(" \t\n`*\"'")
    return " ".join(bare.removeprefix("sym:").split())


def _addresses(value: object) -> list[str]:
    if not isinstance(value, list):
        raise ValueError("Expected a list of addresses")
    return [str(Address.parse(address)) for address in value]


@dataclass(frozen=True)
class Claim:
    id: str
    text: str
    addresses: list[str]
    confidence: Confidence
    basis: Basis
    item: str = ""
    polarity: Polarity | None = None
    rule_ids: tuple[str, ...] = ()
    refutes: str = ""

    def to_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=True, separators=(",", ":"))

    @classmethod
    def from_json(cls, text: str) -> Claim:
        return cls.from_dict(json.loads(text))

    @classmethod
    def from_dict(cls, value: object) -> Claim:
        if not isinstance(value, dict):
            raise ValueError("Expected a claim object")
        name, text, item = value.get("id"), value.get("text"), value.get("item", "")
        confidence, basis, polarity = value.get("confidence"), value.get("basis"), value.get("polarity")
        rule_ids, refutes = value.get("rule_ids", []), value.get("refutes", "")
        if (not isinstance(name, str) or not name.strip() or not isinstance(text, str)
                or not isinstance(item, str) or confidence not in _CONFIDENCE or basis not in ("read", "inferred")
                or polarity not in (None, "positive", "negative") or (polarity and not normalize_item(item))
                or not isinstance(rule_ids, list) or any(not isinstance(rule, str) or not rule.strip()
                                                        for rule in rule_ids)
                or not isinstance(refutes, str)):
            raise ValueError("Invalid claim fields")
        return cls(name, text, _addresses(value.get("addresses")), confidence, basis, item, polarity,
                   tuple(dict.fromkeys(rule.strip() for rule in rule_ids)), refutes.strip())


@dataclass(frozen=True)
class Coverage:
    seen: list[str] = field(default_factory=list)
    unseen: list[str] = field(default_factory=list)
    reasons: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class ContextMessage:
    src: str
    dst: str
    kind: MessageKind
    claims: list[Claim] = field(default_factory=list)
    coverage: Coverage = field(default_factory=Coverage)
    requests: list[str] = field(default_factory=list)

    def to_json(self) -> str:
        data = asdict(self)
        if not self.coverage.reasons:
            del data["coverage"]["reasons"]
        return json.dumps(data, ensure_ascii=True, separators=(",", ":"))

    @classmethod
    def _parse(cls, data: object, src: str, dst: str, coverage: Coverage) -> ContextMessage:
        if not isinstance(data, dict) or data.get("kind") not in _KINDS or not isinstance(data.get("claims"), list):
            raise ValueError("Expected a context message object")
        claims = [Claim.from_dict(value) for value in data["claims"]]
        if len({claim.id for claim in claims}) != len(claims):
            raise ValueError("Claim IDs must be unique within a message")
        return cls(src, dst, data["kind"], claims, coverage, _addresses(data.get("requests")))

    @classmethod
    def from_json(cls, text: str) -> ContextMessage:
        data = json.loads(text)
        if not isinstance(data, dict) or any(not isinstance(data.get(key), str) for key in ("src", "dst")):
            raise ValueError("Expected a context message with src and dst")
        coverage = data.get("coverage")
        if not isinstance(coverage, dict):
            raise ValueError("Expected a coverage object")
        unseen = _addresses(coverage.get("unseen"))
        reasons = coverage.get("reasons", {})
        if (not isinstance(reasons, dict)
                or any(key not in unseen or not isinstance(reason, str) for key, reason in reasons.items())):
            raise ValueError("Expected reasons keyed by unseen address")
        return cls._parse(data, data["src"], data["dst"],
                          Coverage(_addresses(coverage.get("seen")), unseen, reasons))

    @classmethod
    def from_model(cls, text: str, *, src: str, dst: str, coverage: Coverage) -> ContextMessage:
        try:
            return cls._parse(json.loads(text), src, dst, coverage)
        except (ValueError, RecursionError):
            return cls(src, dst, "finding", [Claim("raw", text[:300], [], "low", "inferred")], coverage)

    def render(self, budget_tokens: int, *, trace: object | None = None) -> str:
        """Always include unseen addresses and requests, even if they alone exceed the budget."""
        unseen = [f"{value} ({self.coverage.reasons[value]})" if value in self.coverage.reasons else value
                  for value in self.coverage.unseen]
        signals = (f"{self.src} → {self.dst} ({self.kind})\n"
                   f"Unseen: {', '.join(unseen) or '(none)'}\n"
                   f"Requests: {', '.join(self.requests) or '(none)'}")
        seen = f"\nSeen: {', '.join(self.coverage.seen) or '(none)'}"

        def display(kept: set[int], limit: int = 0) -> str:
            lines = [signals]
            if cut := len(self.claims) - len(kept):
                lines.append(f"Claims cut: {cut}")
            for i, claim in enumerate(self.claims):
                if i not in kept:
                    continue
                label = f" {' '.join(claim.item.split())}" if claim.item else ""
                verdict = f"/{claim.polarity}" if claim.polarity else ""
                rules = f" rules={', '.join(' '.join(rule.split()) for rule in claim.rule_ids)}" if claim.rule_ids else ""
                dispute = f" refutes={claim.refutes}" if claim.refutes else ""
                evidence = f" @ {', '.join(claim.addresses)}" if claim.addresses else ""
                snippet = tokens.truncate_to(" ".join(claim.text.split()), limit, marker="…")
                detail = f" — {snippet}" if snippet else ""
                lines.append(f"- {claim.id}{label} [{claim.confidence}/{claim.basis}{verdict}]"
                             f"{rules}{dispute}{evidence}{detail}")
            return "\n".join(lines)

        kept = set(range(len(self.claims)))
        drop_order = sorted(kept, key=lambda i: (_CONFIDENCE.index(self.claims[i].confidence), i), reverse=True)
        if tokens.estimate(display(kept)) > budget_tokens:
            first, last = 0, len(drop_order)
            while first < last:
                count = (first + last) // 2
                if tokens.estimate(display(kept.difference(drop_order[:count]))) <= budget_tokens:
                    last = count
                else:
                    first = count + 1
            kept.difference_update(drop_order[:first])
        low, high = 0, max((tokens.estimate(self.claims[i].text) for i in kept), default=0)
        while low < high:
            middle = (low + high + 1) // 2
            if tokens.estimate(display(kept, middle)) <= budget_tokens:
                low = middle
            else:
                high = middle - 1
        text = display(kept, low)
        rendered = text + seen if tokens.estimate(text + seen) <= budget_tokens else text
        if trace is not None:
            before = display(set(range(len(self.claims))), 1_000_000)
            trace.instant("context_message", "message", args={
                "src": self.src, "dst": self.dst, "kind": self.kind,
                "claims_before": len(self.claims), "claims_after": len(kept),
                "cut": [self.claims[i].id for i in range(len(self.claims)) if i not in kept],
                "chars_before": len(before), "chars_after": len(rendered),
                "tokens_before": tokens.estimate(before), "tokens_after": tokens.estimate(rendered),
                "unseen_kept": len(self.coverage.unseen), "requests_kept": len(self.requests),
                "budget": budget_tokens,
            }, agent=self.src)
        return rendered
