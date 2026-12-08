"""Render the policy, release overlays and implementation for cross-suite repos."""

from collections.abc import Iterable, Iterator
from random import Random

from ases import tokens
from ases.bench.synth.embed import _module_source
from ases.knowledge.address import Address

from .cross_model import CAMPAIGNS, CATEGORIES, DEFAULT_HANDLING, MARKETS, TIERS, Market, Release, markets

PROFILES = "docs/checkout/profiles.md#checkout-profiles/supported-profiles"
GLOSSARY = "docs/checkout/glossary.md#checkout-glossary/api-vocabulary"
POLICY = "docs/policy/pricing.md#membership-policy/baselines"
AMENDMENTS = "docs/policy/amendments.md#market-amendments/revisions"
ERRATA = "docs/policy/errata.md#pricing-errata/corrections"
OFFERS = "docs/campaigns/offer-policy.md#campaign-policy/enrollment"
DOCKET = "docs/deployment/docket.md#release-docket/live-selection"
OVERLAYS = "config/release-overlays.toml"
IMPLEMENTATION = "shop/live_checkout.py"
DOCUMENTS = (PROFILES, GLOSSARY, POLICY, AMENDMENTS, ERRATA, OFFERS, DOCKET)

# The five evidence files together exceed the capacity of two 60K regions.
_ANCHOR_TOKENS = 24_200
_SHARD_TOKENS = 3_800


def key(*parts: str) -> str:
    return str(Address("key", OVERLAYS, parts))


def symbol(name: str) -> str:
    return f"shop.live_checkout.{name}"


def handler(market: Market) -> str:
    return f"combine_{market.code}_offer"


def _table(headers: tuple[str, ...], rows: Iterable[tuple]) -> str:
    return "\n".join("| " + " | ".join(map(str, row)) + " |" for row in (headers, ("---",) * len(headers), *rows)) + "\n"


def _switch(value: bool) -> str:
    return "yes" if value else "no"


def _documents(territories: tuple[Market, ...]) -> dict[str, str]:
    profiles = """# Checkout profiles

## Supported profiles

These are all the tuples offered by live checkout. Use the [checkout glossary](glossary.md)
to convert the counter vocabulary into API arguments. Each profile accepts its listed offer.

""" + _table(("Portal label", "Market", "Tier", "Category"),
             ((route.name, m.name, route.tier, route.category) for m in territories for route in m.routes))
    glossary = """# Checkout glossary

## API vocabulary

The pricing service uses the following exact values for counter labels. Campaign aliases
identify individual offer tables inside a release. Release labels are owned by the
[release docket](../deployment/docket.md), which maps them to overlay IDs.

""" + _table(("Kind", "Counter label", "API value"),
             ((kind, label, value) for kind, mapping in (("market", MARKETS), ("tier", TIERS),
                                                         ("category", CATEGORIES), ("campaign", CAMPAIGNS))
              for label, value in mapping.items()))
    policy = """# Membership policy

## Baselines

Member discounts are whole percentages. The cap in the table applies to the protected tier.
The other tier has a cap 4 percentage points higher. The cap applies to the member term
before combining it with a campaign offer. A baseline has no offer hold.

Start with the baseline. Replace its cap and release label with those of the current
[market amendment](amendments.md#revisions), then apply any current
[correction](errata.md#corrections). Use the [release docket](../deployment/docket.md#live-selection)
to select the date and translate the resulting label. A missing overlay setting uses the
defaults of the checkout service.

""" + _table(("Market", "Protected tier", "Member cap", "Release label"),
             ((m.name, m.protected_tier, m.baseline.cap, m.baseline.label) for m in territories))
    amendments = """# Market amendments

## Revisions

For each market use the most recent approved amendment starting on or before the docket date.
Draft and withdrawn rows are retained for review. A future start means the amendment is pending.
An offer hold blocks stacking even for an enrolled campaign unless the current correction
explicitly clears it. Apply the baseline's allowance to the other tier.

""" + _table(("Market", "Amendment", "Starts", "Status", "Member cap", "Release label", "Offer hold"),
             ((m.name, row.name, row.date, row.status, row.release.cap, row.release.label, _switch(row.hold))
              for m in territories for row in m.amendments))
    errata = """# Pricing errata

## Corrections

A correction applies to the named amendment of the same market. Use the latest approved row
whose start is between the current amendment's start and the docket date, inclusive.
It replaces that amendment's member cap and release label. A clearance lifts the offer hold
for the selected amendment only. A row against a superseded amendment has no effect.

""" + _table(("Market", "Correction", "Amends", "Starts", "Status", "Member cap", "Release label", "Clearance"),
             ((m.name, row.name, row.amends, row.date, row.status, row.release.cap, row.release.label,
               _switch(row.clearance)) for m in territories for row in m.errata))
    offers = """# Campaign policy

## Enrollment

Select the campaign by the exact market, tier and category of the checkout profile. Resolve
its offer label through the glossary. Enrolled tuples must add the member and offer terms
when the current membership decision permits stacking. For all other tuples use the larger
of the two terms. An offer hold under the market amendment takes priority over enrollment
until a current correction clears that hold.

""" + _table(("Market", "Tier", "Category", "Offer label", "Stack enrollment"),
             ((m.name, route.tier, route.category, route.campaign, _switch(route.enrolled))
              for m in territories for route in m.routes))
    docket = f"""# Release docket

## Live selection

Evaluate the current checkout as of {territories[0].day}.

Once the policy has supplied a release label, look up its overlay ID below. The table includes
labels that are staged or retained for replay. The policy's date and approval rules determine
which label to use. Pass the selected overlay ID to `shop.live_checkout.quote`.

""" + _table(("Release label", "Overlay ID"),
             sorted((release.label, release.key) for m in territories for release in m.releases()))
    docket += "\n## Deprecated docket\n\nReplay dates in May 2026 applied only to the old checkout.\n"
    return dict(zip(DOCUMENTS, (profiles, glossary, policy, amendments, errata, offers, docket), strict=True))


def membership_table(market: Market, release: Release, *, rate: int | None = None) -> str:
    protected = market.protected_tier
    primary_rate = market.rate(release, protected) if rate is None else rate
    [other] = (tier for tier in TIERS if tier != protected)
    return (f"[{release.key}.membership]\n{TIERS[protected]} = {primary_rate}\n"
            f"{TIERS[other]} = {market.rate(release, other)}\n\n")


def _overlays(territories: tuple[Market, ...], rng: Random, anchor_tokens: int) -> str:
    parts = ["# Release overlays. Activation is determined by the written pricing decision and release docket.\n\n"]
    for m in territories:
        for release in m.releases():
            parts.append(membership_table(m, release))
            rates = dict(zip(CAMPAIGNS, release.offers, strict=True))
            for route in m.routes:
                parts.append(f"[{release.key}.{CAMPAIGNS[route.campaign]}]\n"
                             f"percent = {rates[route.campaign]}\nstack = {str(m.stack(release, route)).lower()}\n\n")
            parts.append(f"[{release.key}.settlement]\nquantum_cents = {release.quantum}\n")
            if release.fee is not None:
                parts.append(f"handling_cents = {release.fee}\n")
            parts.append("\n")
    parts.append("# Archived simulator snapshots under `replay` are excluded from checkout.\n")
    length = sum(map(len, parts))
    number = 1
    while length < anchor_tokens * tokens.CHARS_PER_TOKEN:
        m = rng.choice(territories)
        record = (f"\n[replay.window_{number:03d}]\nmarket = {m.code!r}\n"
                  f"profile = {rng.choice(m.routes).name!r}\n"
                  f"member_cap = {rng.randrange(9, 33)}\npercent = {rng.randrange(3, 17)}\n"
                  f"stack = {str(rng.choice((True, False))).lower()}\nstate = 'retired'\n")
        parts.append(record)
        length += len(record)
        number += 1
    return "".join(parts)


def combine_source(market: Market, *, invert: bool = False) -> str:
    route = market.primary
    pair = (TIERS[route.tier], CATEGORIES[route.category])
    relation = "==" if invert else "!="
    allow = invert and not market.stack(market.decision()[0], route)
    return (f"def {handler(market)}(tier: str, category: str, member: int, offer: int, stack: bool) -> int:\n"
            f"    if (tier, category) {relation} {pair!r}:\n"
            f"        stack = {allow!r}\n"
            "    return member + offer if stack else max(member, offer)\n")


def _implementation(territories: tuple[Market, ...], rng: Random, anchor_tokens: int) -> str:
    handlers = "\n\n".join(combine_source(m) for m in territories)
    table = "\n".join(f"    {m.code!r}: {handler(m)}," for m in territories)
    implementation = f'''"""Runtime checkout for approved portal profiles and deployment releases."""

from dataclasses import dataclass
from functools import lru_cache

from shop._settings import load_settings

OVERLAYS = {OVERLAYS!r}
DEFAULT_HANDLING = {DEFAULT_HANDLING}


@lru_cache(maxsize=1)
def _settings() -> dict:
    return load_settings(OVERLAYS)


def checkout_terms(tier: str, release: str, campaign: str) -> tuple[int, int, bool]:
    settings = _settings()[release]
    member = settings.get("membership", {{}}).get(tier, 4)
    offer = settings.get(campaign, {{}})
    return member, offer.get("percent", 0), offer.get("stack", False)


{handlers}

_COMBINE = {{
{table}
}}


def discount_percent(market: str, tier: str, category: str, release: str, campaign: str) -> int:
    member, offer, stack = checkout_terms(tier, release, campaign)
    return _COMBINE[market](tier, category, member, offer, stack)


def quote(unit_cents: int, units: int, *, market: str, tier: str, category: str, release: str, campaign: str) -> int:
    subtotal = unit_cents * units
    percentage = discount_percent(market, tier, category, release, campaign)
    discounted = subtotal - subtotal * percentage // 100
    settlement = _settings()[release].get("settlement", {{}})
    total = discounted + settlement.get("handling_cents", DEFAULT_HANDLING)
    step = settlement.get("quantum_cents", 1)
    return (total + step - 1) // step * step


'''
    # Reuse the SynthShop record helpers for the rest of the implementation file.
    extra = _module_source("settlement_record", anchor_tokens + 100 - tokens.estimate(implementation), 0, rng, set())
    _, _, helpers = extra.partition("\n\n\n")
    return implementation + helpers


def _archive(source: str, territories: tuple[Market, ...], target: int, rng: Random) -> str:
    parts = [source, "\n## Deprecated replay records\n\nThese observations describe retired deployments.\n"]
    length = sum(map(len, parts))
    ordinal = 1
    while length < target * tokens.CHARS_PER_TOKEN:
        m = rng.choice(territories)
        rows = [(f"replay-{ordinal:03d}-{i:02d}", m.name, rng.choice(m.routes).name, rng.choice(m.releases()).label,
                 rng.randint(9, 31), _switch(rng.choice((True, False))), "retired") for i in range(1, 13)]
        block = (f"\n### Replay docket {ordinal}\n\n"
                 f"Support sampled {m.name} settlement receipts in 2026 for cutoff and rounding comparisons.\n"
                 "The cap and offer hold below were captured before production reconciliation.\n\n" +
                 _table(("Receipt", "Market", "Portal label", "Release label", "Member cap", "Offer hold", "Status"), rows))
        parts.append(block)
        length += len(block)
        ordinal += 1
    return "".join(parts)


def sources(seed: int, target: int) -> Iterator[tuple[str, str]]:
    if target <= 0:
        raise ValueError("target_tokens must be positive")
    from .generator import _SETTINGS_SOURCE

    rng = Random(seed ^ 0x25D0C)
    territories = markets(seed)
    # Compact runs keep the active evidence and scale down the archived records.
    anchor_tokens = min(_ANCHOR_TOKENS, target // 6)
    files = {"shop/__init__.py": '"""Live checkout and settlement."""\n', "shop/_settings.py": _SETTINGS_SOURCE}
    for address, doc in _documents(territories).items():
        name = Address.parse(address).path
        files[name] = _archive(doc, territories, anchor_tokens, rng) if address in {
            POLICY, AMENDMENTS, ERRATA
        } else doc
    files[OVERLAYS] = _overlays(territories, rng, anchor_tokens)
    files[IMPLEMENTATION] = _implementation(territories, rng, anchor_tokens)
    yield from files.items()

    used = sum(map(tokens.estimate, files.values()))
    shard = 1
    while used < target:
        size = min(_SHARD_TOKENS, target - used)
        if shard % 4 == 0:
            doc = _archive(f"# Reconciliation batch {shard}\n", territories, size, rng)
            yield f"docs/operations/batch-{shard:04d}.md", doc
            used += tokens.estimate(doc)
        else:
            source = _module_source(f"settlement_{shard:04d}", size, shard, rng, set())
            yield f"shop/records_{shard:04d}.py", source
            used += tokens.estimate(source)
        shard += 1
