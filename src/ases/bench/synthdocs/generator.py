"""Render a SynthShop-based repository with addressable specifications and settings."""

import json
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from random import Random

from ases import tokens
from ases.bench.synth.embed import _module_source
from ases.bench.synth.generator import _build_repo

from .model import Domain, domains

PRESETS = {"150k": 150_000, "750k": 750_000, "900k": 900_000, "10m": 10_000_000}
SUITES = ("dev", "cross")
_SHARD_TOKENS = 3_800

_SETTINGS_SOURCE = '''"""Load checkout settings from the repository's deployment overlays."""

import configparser
import json
from pathlib import Path
import tomllib

_ROOT = Path(__file__).resolve().parents[1]


def load_settings(path: str) -> dict:
    source = _ROOT / path
    text = source.read_text(encoding="utf-8")
    if source.suffix == ".json":
        return json.loads(text)
    if source.suffix == ".toml":
        return tomllib.loads(text)
    parser = configparser.ConfigParser(interpolation=None)
    parser.read_string(text)
    return {section: {key: json.loads(value) for key, value in parser.items(section)}
            for section in parser.sections()}
'''


@dataclass(frozen=True)
class RepoMeta:
    seed: int
    target_tokens: int
    files: dict[str, int]

    @property
    def actual_tokens(self) -> int:
        return sum(self.files.values())

    @property
    def doc_tokens(self) -> int:
        return sum(size for path, size in self.files.items() if path.startswith("docs/"))


def config_source(domain: Domain, settings: dict[str, dict[str, int | bool]]) -> str:
    if domain.suffix == "json":
        return json.dumps(settings, indent=2) + "\n"
    return "\n\n".join(
        "\n".join([f"[{section}]", *(f"{key} = {json.dumps(value)}" for key, value in values.items())])
        for section, values in settings.items()
    ) + "\n"


def code_source(domain: Domain) -> str:
    result = "return subtotal" if domain.service_cents is None else "return apply_service(subtotal)"
    source = f'''"""Quote checkout for the {domain.name} domain."""

from shop._settings import load_settings

SETTINGS = {domain.config!r}


def tier_rate(market: str, tier: str) -> int:
    rates = load_settings(SETTINGS).get("rates", {{}})
    return rates.get(f"{{market}}_{{tier}}", 2)


def discount_percent(market: str, tier: str, category: str, promotion: bool) -> int:
    member = tier_rate(market, tier)
    if not promotion:
        return member
    settings = load_settings(SETTINGS).get("promotions", {{}})
    offer = settings.get(f"{{market}}_{{category}}", 0)
    if settings.get(f"{{market}}_stack_enabled", False):
        return member + offer
    return max(member, offer)


def quote(unit_cents: int, units: int, *, market: str, tier: str, category: str, promotion: bool) -> int:
    subtotal = unit_cents * units
    subtotal -= subtotal * discount_percent(market, tier, category, promotion) // 100
    {result}
'''
    if domain.service_cents is not None:
        source += '''

def apply_service(subtotal: int) -> int:
    settings = load_settings(SETTINGS).get("service", {})
    total = subtotal + settings.get("fee_cents", 0)
    step = settings.get("round_to_cents", 1)
    return (total + step - 1) // step * step
'''
    return source


def _spec(domain: Domain) -> str:
    primary, regional = domain.profiles
    cap, regional_cap = domain.limits
    stack = "required" if domain.stacking else "forbidden"
    regional_stack = "forbidden" if domain.stacking else "required"
    rows = "\n".join(f"| {p.label} | `{p.market}` | `{p.tier}` | `{p.category}` | `{str(p.promotion).lower()}` |"
                     for p in domain.profiles)
    return f'''# {domain.name.title()} product specification

This contract covers the customer-facing checkout quote. The [design notes](design.md)
show where the deployment settings enter the calculation.

## Active policies

The tier cap applies to the membership component before promotions. The stacking rule
applies when a promotion is enabled and both components are positive. Where stacking is
forbidden use the larger component. Where it is required add the components.

| Rule ID | Market | Tier or category | Requirement |
| --- | --- | --- | --- |
| {domain.rule_id("CAP")} | `{primary.market}` | tier `{primary.tier}` | at most {cap} % |
| {domain.rule_id("STACK")} | `{primary.market}` | category `{primary.category}` | stacking {stack} |

## Regional policies

Sales in `{regional.market}` use a separate contract. A similar tier or category name
does not make the rules interchangeable between markets.

| Rule ID | Market | Tier or category | Requirement |
| --- | --- | --- | --- |
| {domain.rule_id("LOCAL-CAP")} | `{regional.market}` | tier `{regional.tier}` | at most {regional_cap} % |
| {domain.rule_id("LOCAL-STACK")} | `{regional.market}` | category `{regional.category}` | stacking {regional_stack} |

## Checkout profiles

Translate the customer portal label to the pricing API arguments using this table.
The promotion argument records whether the customer accepted the category offer.
Pass the unit price in cents and the quantity separately to `{domain.symbol("quote")}`.

| Portal label | Market | Tier | Category | Promotion |
| --- | --- | --- | --- | --- |
{rows}

## 已废弃 / deprecated checkout policy

This section is retained to interpret archived quotes and was superseded by [Active policies](#active-policies).

| Rule ID | Market | Tier or category | Requirement |
| --- | --- | --- | --- |
| {domain.rule_id("OLD-CAP")} | `{primary.market}` | tier `{primary.tier}` | at most {cap - 4} % |
| {domain.rule_id("OLD-STACK")} | `{primary.market}` | category `{primary.category}` | stacking {regional_stack} |
'''


def _design(domain: Domain) -> str:
    service = (f"`{domain.symbol('apply_service')}` handles the optional service fees and settlement increment."
               if domain.service_cents is not None else "The checkout returns the merchandise total in cents.")
    return f'''# {domain.name.title()} design notes

The [product specification](spec.md) defines the market policies and checkout profiles.
The pricing implementation is in [{domain.name}_pricing.py](../../{domain.code}).

## Settings ownership

Read the [deployment overlay](../../{domain.config}) at checkout. Set explicit values for
markets that participate in the offer. The defaults in code cover profiles outside that rollout.

| Concern | Declaration | Consumer |
| --- | --- | --- |
| Membership | `{domain.key('rates')}` | `{domain.symbol('tier_rate')}` |
| Category offer | `{domain.key('promotions')}` | `{domain.symbol('discount_percent')}` |

## Quote settlement

{service} The returned value is the checkout amount before any later refunds.
The [profile table](spec.md#checkout-profiles) is maintained with the product contract.
'''


def _notes(domain: Domain, shard: int, target: int, rng: Random) -> str:
    parts = [f"# {domain.name.title()} deployment notes {shard}\n\n"
             "For live checkout refer to [the product contract](spec.md#active-policies) and "
             "[the design notes](design.md). This appendix records rollout observations.\n"]
    used = tokens.estimate(parts[0])
    while used < target:
        profile = rng.choice(domain.profiles)
        event = rng.choice(("Retry sample", "Shadow rollout", "Reconciliation", "Support replay", "Cache warmup"))
        offset = rng.randint(1, 5)
        note = f'''
## {event} {len(parts)}

Operations replayed archived checkout traffic for the `{profile.market}` market to compare
receipt lookup over {offset} reporting intervals. The portal labels in stored receipts may
follow an older revision of the [checkout profiles](spec.md#checkout-profiles).

| Observation | Recorded sample |
| --- | --- |
| Batch reference | `{domain.name}-{shard}-{rng.randrange(1000, 9999)}` |
| Receipts | {rng.randint(80, 980)} |
| Replay tier | `{profile.tier}` |
| Historical offer | {rng.randint(3, 28)} % |

The percentages are observations from replay traffic. Use the current [deployment overlay](../../{domain.config})
and the [market contract](spec.md#regional-policies) when reviewing live receipts.
'''
        parts.append(note)
        used += tokens.estimate(note)
    return "".join(parts)


def _sources(seed: int, target: int, policies: tuple[Domain, ...]) -> Iterator[tuple[str, str]]:
    core = {"shop/__init__.py": '"""SynthDocs checkout and shop records."""\n'}
    if target >= 30_000:
        core.update(_build_repo(seed, 8_000).sources)
    core["shop/_settings.py"] = _SETTINGS_SOURCE
    for domain in policies:
        core.update({
            domain.code: code_source(domain), domain.config: config_source(domain, domain.settings()),
            domain.contract: _spec(domain), f"docs/{domain.name}/design.md": _design(domain),
        })
    yield from core.items()

    docs = sum(tokens.estimate(source) for path, source in core.items() if path.startswith("docs/"))
    other = sum(tokens.estimate(source) for path, source in core.items() if not path.startswith("docs/"))
    # Keep the minimum complete fixture when the requested target is smaller than the contracts.
    goal = max(target, 4 * docs, (4 * other + 2) // 3)
    rng = Random(seed ^ 0xD0C5)
    shard = 0
    while docs < goal // 4:
        domain = policies[shard % len(policies)]
        source = _notes(domain, shard, min(_SHARD_TOKENS, goal // 4 - docs), rng)
        yield f"docs/{domain.name}/operations-{shard:04}.md", source
        docs += tokens.estimate(source)
        shard += 1
    shard = 0
    while other + docs < goal:
        domain = policies[shard % len(policies)]
        size = min(_SHARD_TOKENS, goal - other - docs)
        source = _module_source(f"{domain.name}_records_{shard:04}", size, shard, rng, set())
        yield f"shop/records_{domain.name}_{shard:04}.py", source
        other += tokens.estimate(source)
        shard += 1


def generate(seed: int, target_tokens: int, out_dir: Path, *, suite: str = "dev") -> RepoMeta:
    """Write a clean SynthDocs tree. Tasks apply their own mutations on checkout."""
    if suite == "dev":
        sources = _sources(seed, target_tokens, domains(seed, target_tokens))
    elif suite == "cross":
        from .cross_repo import sources as cross_sources

        sources = cross_sources(seed, target_tokens)
    else:
        raise ValueError(f"Unknown SynthDocs suite {suite!r}")
    files = {}
    for name, source in sources:
        path = out_dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8", newline="\n")
        files[name] = tokens.estimate(source)
    meta = RepoMeta(seed, target_tokens, files)
    data = {"kind": "synthdocs", "seed": seed, "target_tokens": target_tokens,
            "actual_tokens": meta.actual_tokens, "doc_tokens": meta.doc_tokens, "files": files}
    if suite != "dev":
        data["suite"] = suite
    (out_dir / ".synth_meta.json").write_text(json.dumps(data, sort_keys=True, separators=(",", ":")) + "\n",
                                             encoding="utf-8", newline="\n")
    return meta
