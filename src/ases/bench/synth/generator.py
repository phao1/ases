"""Generate a reproducible Python shop and its cross-module call chains."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from random import Random
from typing import Iterable

from ._filler import FillerBlock, FillerTestMeta, HelperCheck, helper_block, helper_checks
from ._model import (
    EU_REGIONS,
    Adjustment,
    Chain,
    ChainMeta,
    ContextData,
    Step,
    Symbol,
    sample_case,
)

# Order domains so that a chain can import its successors without import cycles.
_DOMAINS = {
    "catalog": "catalog_item",
    "users": "customer",
    "regions": "market",
    "compliance": "declaration",
    "subscriptions": "plan",
    "inventory": "stock",
    "warehouse": "bin",
    "pricing": "price_quote",
    "currency": "exchange_rate",
    "loyalty": "membership",
    "rewards": "award",
    "promotions": "campaign",
    "coupons": "voucher",
    "discounts": "markdown",
    "packaging": "parcel",
    "shipping": "shipment",
    "routing": "route",
    "tax": "tax_record",
    "fees": "charge",
    "risk": "exposure",
    "fraud": "review",
    "orders": "order",
    "payments": "payment",
    "billing": "bill",
    "invoicing": "invoice",
    "settlement": "settlement",
    "ledgerbook": "journal",
    "returns": "refund",
    "audit": "audit_record",
    "reports": "report",
}
_FLOWS = (
    "checkout", "exchange", "renewal", "bundle", "pickup", "deposit", "upgrade",
    "delivery", "return", "replacement", "wholesale", "restock", "invoice", "preorder",
)
_CONTEXT_SOURCE = '''"""Customer and order details supplied to pricing rules."""

from dataclasses import dataclass


@dataclass
class Context:
    tier: str
    region: str
    qty: int
    sku: str
    channel: str
    day: int
'''
_DATACLASS_IMPORT = "from dataclasses import dataclass\n\n"


@dataclass
class RepoMeta:
    seed: int
    target_tokens: int
    actual_tokens: int
    files: dict[str, int]
    chains: list[ChainMeta]
    filler_tests: list[FillerTestMeta]
    modules: list[str]
    call_graph: dict[str, list[str]]

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class _Pricing:
    rate: int
    gold_off: int
    eu_fee: int
    region_fees: dict[str, int]
    default_fee: int
    floor: int
    per_unit: int

    def source(self) -> str:
        return f'''"""Shared rates, fees, and pricing thresholds in cents."""

PERCENT = 100
RATE = {self.rate}
EU_REGIONS = {EU_REGIONS!r}
GOLD_OFF = {self.gold_off}
EU_FEE = {self.eu_fee}
SURCHARGE_BY_REGION = {self.region_fees!r}
DEFAULT_SURCHARGE = {self.default_fee}
FLOOR = {self.floor}
PER_UNIT = {self.per_unit}
'''

    def membership(self) -> Adjustment:
        def apply(amount: int, ctx: ContextData) -> int:
            if ctx.tier == "gold":
                return amount - self.gold_off
            if ctx.region in EU_REGIONS:
                return amount + self.eu_fee
            return amount

        return Adjustment(
            '    if ctx.tier == "gold":\n'
            "        amount -= config.GOLD_OFF\n"
            "    elif ctx.region in config.EU_REGIONS:\n"
            "        amount += config.EU_FEE\n",
            apply,
            ("config",),
        )

    def surcharge(self) -> Adjustment:
        return Adjustment(
            "    amount += config.SURCHARGE_BY_REGION.get(ctx.region, config.DEFAULT_SURCHARGE)\n",
            lambda amount, ctx: amount + self.region_fees.get(ctx.region, self.default_fee),
            ("config",),
            ("+=", "-="),
        )

    def minimum(self) -> Adjustment:
        return Adjustment(
            "    amount = max(amount, config.FLOOR)\n",
            lambda amount, ctx: max(amount, self.floor),
            ("config",),
        )

    def quantity_fee(self) -> Adjustment:
        return Adjustment(
            "    amount += ctx.qty * config.PER_UNIT\n",
            lambda amount, ctx: amount + ctx.qty * self.per_unit,
            ("config",),
            ("+=", "-="),
        )


def _rate(value: int, operand: str) -> Adjustment:
    return Adjustment(
        f"    amount = amount * {operand} // config.PERCENT\n",
        lambda amount, ctx: amount * value // 100,
        ("config",),
        ("* RATE", "* config.RATE") if operand == "RATE" else None,
    )


def _chains(rng: Random, rates: dict[str, int], pricing: _Pricing) -> tuple[Chain, ...]:
    sizes = list(range(2, 9)) * 2
    rng.shuffle(sizes)
    domain_names = list(rates)
    used_sizes: set[int] = set()
    chains: list[Chain] = []
    for flow, k in zip(_FLOWS, sizes, strict=True):
        modules = [domain_names[i] for i in sorted(rng.sample(range(len(rates)), k))]
        steps = [Step(Symbol(modules[0], f"apply_{flow}"), pricing.membership())]
        for module, successor in zip(modules[1:-1], modules[2:]):
            adjustment = rng.choice((
                _rate(rates[module], "RATE"),
                _rate(rates[successor], f"{successor}.RATE"),
                _rate(pricing.rate, "config.RATE"),
                pricing.quantity_fee(),
                pricing.minimum(),
                pricing.surcharge(),
            ))
            steps.append(Step(Symbol(module, f"apply_{flow}"), adjustment))
        terminal = modules[-1]
        if k in used_sizes:
            final_rule = rng.choice((pricing.quantity_fee(), pricing.surcharge()))
        else:
            # A final rate makes a promotion at the preceding step observable at the entry.
            final_rule = _rate(rates[terminal], "RATE")
        used_sizes.add(k)
        steps.append(Step(Symbol(terminal, f"apply_{flow}"), final_rule))
        chains.append(Chain(
            id=flow,
            entry=Symbol(modules[0], f"quote_{flow}"),
            steps=tuple(steps),
            visible=sample_case(rng, rng.randint(1800, 3600)),
        ))
    return tuple(chains)


def _shop_imports(modules: Iterable[str]) -> str:
    return "".join(f"from shop import {module}\n" for module in sorted(modules))


@dataclass
class _DomainSource:
    subject: str
    imports: set[str] = field(default_factory=set)
    definitions: list[str] = field(default_factory=list)
    uses_context: bool = False
    uses_dataclass: bool = False

    def source(self) -> str:
        title = self.subject.replace("_", " ")
        header = f'"""Business rules and record helpers for {title} operations."""\n\n'
        if self.uses_dataclass:
            header += _DATACLASS_IMPORT
        header += _shop_imports(self.imports)
        if self.uses_context:
            header += "from shop.context import Context\n"
        return "\n\n\n".join([header.rstrip(), *(part.rstrip() for part in self.definitions)]) + "\n"


@dataclass(frozen=True)
class _Repository:
    sources: dict[str, str]
    meta: RepoMeta
    chains: tuple[Chain, ...]
    helpers: tuple[HelperCheck, ...]
    filler_blocks: dict[str, list[FillerBlock]]

    def write(self, out_dir: Path) -> None:
        for relpath, source in self.sources.items():
            path = out_dir / relpath
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(source, encoding="utf-8", newline="\n")
        manifest = json.dumps(self.meta.to_dict(), sort_keys=True, separators=(",", ":"))
        (out_dir / ".synth_meta.json").write_text(manifest + "\n", encoding="utf-8", newline="\n")


def _visible_tests(chains: tuple[Chain, ...], helpers: tuple[HelperCheck, ...]) -> str:
    modules = {chain.entry.module for chain in chains} | {helper.symbol.module for helper in helpers}
    imports = _shop_imports(modules) + "from shop.context import Context\n"
    tests = [chain.visible_test() for chain in chains]
    tests.extend(helper.test_source(visible=True) for helper in helpers)
    return "\n\n".join([imports, *tests])


def _build_repo(seed: int, target_tokens: int) -> _Repository:
    if target_tokens <= 0:
        raise ValueError("target_tokens must be positive")

    rng = Random(seed)
    count = min(len(_DOMAINS), 12 + target_tokens // 4_000)
    selected = rng.sample(list(_DOMAINS), count)
    domains = {module: subject for module, subject in _DOMAINS.items() if module in selected}
    rates = dict(zip(domains, rng.sample([rate for rate in range(85, 120) if rate != 100], count)))
    pricing = _Pricing(
        rate=rng.randint(120, 125),
        gold_off=rng.randint(45, 120),
        eu_fee=rng.randint(10, 36),
        region_fees={region: rng.randint(5, 52) for region in ("DE", "FR", "GB", "US")},
        default_fee=rng.randint(5, 25),
        floor=rng.randint(160, 320),
        per_unit=rng.randint(2, 19),
    )
    chains = _chains(rng, rates, pricing)
    helpers = helper_checks(domains, rng)
    modules = {
        module: _DomainSource(subject, definitions=[f"RATE = {rates[module]}"])
        for module, subject in domains.items()
    }
    call_graph: dict[str, list[str]] = {}
    for chain in chains:
        for symbol, source in chain.functions().items():
            modules[symbol.module].definitions.append(source)
            modules[symbol.module].uses_context = True
        call_graph[chain.entry.qualified] = [chain.steps[0].symbol.qualified]
        for index, step in enumerate(chain.steps):
            module = modules[step.symbol.module]
            module.imports.update(step.adjustment.imports)
            successors = chain.steps[index + 1:index + 2]
            module.imports.update(successor.symbol.module for successor in successors)
            call_graph[step.symbol.qualified] = [successor.symbol.qualified for successor in successors]

        used = {step.symbol.module for step in chain.steps}
        decoy = rng.choice([name for name in domains if name not in used])
        modules[decoy].definitions.append(
            f"def apply_{chain.id}_legacy(amount: int, ctx: Context) -> int:\n"
            "    return amount * RATE // 100\n"
        )
        modules[decoy].uses_context = True

    for helper in helpers:
        modules[helper.symbol.module].definitions.append(helper.source)

    sources = {
        "shop/__init__.py": '"""SynthShop business rules."""\n',
        "shop/context.py": _CONTEXT_SOURCE,
        "shop/config.py": pricing.source(),
        "tests/test_visible.py": _visible_tests(chains, helpers),
    }
    char_count = sum(map(len, sources.values())) + sum(len(module.source()) for module in modules.values())
    target_chars = target_tokens * 16 // 5
    index = 0
    domain_modules = list(modules)
    filler_blocks: dict[str, list[FillerBlock]] = {}
    while char_count < target_chars:
        ordinal, offset = divmod(index, len(domain_modules))
        name = domain_modules[offset]
        module = modules[name]
        block = helper_block(module.subject, ordinal, offset, rng)
        filler_blocks.setdefault(name, []).append(block)
        helper = block.source
        module.definitions.append(helper)
        char_count += len(helper) + 2
        if helper.startswith("@dataclass") and not module.uses_dataclass:
            module.uses_dataclass = True
            char_count += len(_DATACLASS_IMPORT)
        index += 1

    sources.update({f"shop/{name}.py": module.source() for name, module in modules.items()})
    files = {path: int(len(source) / 3.2) for path, source in sources.items()}
    actual_tokens = sum(files.values())
    if actual_tokens * 10 > target_tokens * 11:
        raise ValueError(f"The required chains and tests already use {actual_tokens} estimated tokens")

    meta = RepoMeta(
        seed, target_tokens, actual_tokens, files,
        [chain.metadata() for chain in chains],
        [helper.metadata() for helper in helpers],
        ["context", "config", *domains],
        call_graph,
    )
    return _Repository(sources, meta, chains, helpers, filler_blocks)


def generate(seed: int, target_tokens: int, out_dir: Path) -> RepoMeta:
    """Write a shop and its manifest, with the token budget measured over Python files."""
    repo = _build_repo(seed, target_tokens)
    repo.write(out_dir)
    return repo.meta
