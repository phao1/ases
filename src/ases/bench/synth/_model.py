"""The source and integer model of a SynthShop call chain."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict, dataclass
from random import Random
from typing import TypedDict

EU_REGIONS = ("DE", "FR", "IE", "NL")
REGIONS = (*EU_REGIONS, "AU", "CA", "GB", "SG", "US")
TIERS = ("basic", "silver", "gold")


class ChainMeta(TypedDict):
    id: str
    k: int
    entry: str
    steps: list[str]
    files: list[str]


@dataclass(frozen=True)
class ContextData:
    tier: str
    region: str
    qty: int
    sku: str
    channel: str
    day: int


@dataclass(frozen=True)
class Case:
    amount: int
    ctx: ContextData

    def context_source(self) -> str:
        fields = ", ".join(f"{name}={value!r}" for name, value in asdict(self.ctx).items())
        return f"Context({fields})"


def sample_case(
    rng: Random, amount: int, *, tier: str | None = None, region: str | None = None
) -> Case:
    return Case(
        amount,
        ContextData(
            tier=rng.choice(TIERS) if tier is None else tier,
            region=rng.choice(REGIONS) if region is None else region,
            qty=rng.randint(1, 12),
            sku=f"SKU-{rng.randint(101, 999)}",
            channel=rng.choice(("web", "partner", "store")),
            day=rng.randint(1, 7),
        ),
    )


@dataclass(frozen=True)
class Symbol:
    module: str
    name: str

    @property
    def qualified(self) -> str:
        return f"{self.module}.{self.name}"

    @property
    def file(self) -> str:
        return f"shop/{self.module}.py"


@dataclass(frozen=True)
class Adjustment:
    body: str
    apply: Callable[[int, ContextData], int]
    imports: tuple[str, ...] = ()
    fault: tuple[str, str] | None = None


@dataclass(frozen=True)
class Step:
    symbol: Symbol
    adjustment: Adjustment


@dataclass(frozen=True)
class Promotion:
    step_index: int
    code: str
    cents_off: int


def _function(symbol: Symbol, body: str, *, promo: bool) -> str:
    params = "amount: int, ctx: Context"
    if promo:
        params += ", *, promo: str | None = None"
    return f"def {symbol.name}({params}) -> int:\n{body}"


def _return_call(symbol: str, *, promo: bool) -> str:
    args = "amount, ctx, promo=promo" if promo else "amount, ctx"
    return f"    return {symbol}({args})\n"


@dataclass(frozen=True)
class Chain:
    id: str
    entry: Symbol
    steps: tuple[Step, ...]
    visible: Case

    @property
    def k(self) -> int:
        return len(self.steps)

    def metadata(self) -> ChainMeta:
        return {
            "id": self.id,
            "k": self.k,
            "entry": self.entry.qualified,
            "steps": [step.symbol.qualified for step in self.steps],
            "files": [step.symbol.file for step in self.steps],
        }

    def evaluate(self, case: Case, promotion: Promotion | None = None) -> int:
        amount = case.amount
        for index, step in enumerate(self.steps):
            amount = step.adjustment.apply(amount, case.ctx)
            if promotion is not None and index == promotion.step_index:
                amount -= promotion.cents_off
        return amount

    def functions(self, promotion: Promotion | None = None) -> dict[Symbol, str]:
        scenario = self.entry.name.removeprefix("quote_").replace("_", " ")
        entry_body = f'    """Quote the {scenario} amount in cents."""\n'
        entry_body += _return_call(self.steps[0].symbol.name, promo=promotion is not None)
        source = {self.entry: _function(self.entry, entry_body, promo=promotion is not None)}

        target = promotion.step_index if promotion is not None else -1
        for index, step in enumerate(self.steps):
            body = step.adjustment.body
            if promotion is not None and index == target:
                body += f"    if promo == {promotion.code!r}:\n"
                body += f"        amount -= {promotion.cents_off}\n"
            if index + 1 < self.k:
                body += _return_call(self.steps[index + 1].symbol.qualified, promo=index < target)
            else:
                body += "    return amount\n"
            source[step.symbol] = _function(step.symbol, body, promo=index <= target)
        return source

    def visible_test(self) -> str:
        return (
            f"def test_{self.entry.name}() -> None:\n"
            f"    ctx = {self.visible.context_source()}\n"
            f"    assert {self.entry.qualified}({self.visible.amount}, ctx) == "
            f"{self.evaluate(self.visible)}\n"
        )
