"""Build portable, read-only SynthDocs tasks and their addressed answer keys."""

from dataclasses import dataclass
from random import Random
from typing import TypedDict

from ases.bench._patches import Patch
from ases.bench.schema import Task

from .generator import code_source, config_source
from .model import Domain, Profile, domains

_AUDIT_PROMPT = (
    "Audit the checkout implementation and deployment settings against every current policy in the "
    "product specifications. Include regional policies for their own markets. Ignore sections marked "
    "已废弃 / deprecated. Use the effective behaviour with the supplied configuration, including "
    "overrides of code defaults. Report each declaration responsible for a violation. When a lookup "
    "correctly uses a noncompliant setting, report the setting key. When compliant settings produce "
    "noncompliant behaviour, report the function responsible. Do not report callers that merely pass "
    "through a violation. You may read files but may not execute code."
)


class Truth(TypedDict):
    item: str
    addresses: list[str]  # primary source first, followed by supporting evidence


@dataclass(frozen=True)
class _Violation:
    patch: Patch
    truth: Truth


def _setting_violation(domain: Domain, section: str, key: str, value: int | bool,
                       function: str) -> _Violation:
    settings = domain.settings()
    original = config_source(domain, settings)
    settings[section][key] = value
    address = domain.key(section, key)
    return _Violation(
        {"file": domain.config, "old": original, "new": config_source(domain, settings)},
        {"item": address, "addresses": [address, domain.heading("active-policies"),
                                        f"sym:{domain.symbol(function)}"]},
    )


def _code_violation(domain: Domain, function: str, old: str, new: str, *keys: str) -> _Violation:
    source = code_source(domain)
    if source.count(old) != 1:
        raise ValueError(f"Expected one mutation point in {domain.code}")
    symbol = domain.symbol(function)
    return _Violation(
        {"file": domain.code, "old": old, "new": new},
        {"item": symbol, "addresses": [f"sym:{symbol}", domain.heading("active-policies"), *keys]},
    )


def _cap_setting(domain: Domain) -> _Violation:
    return _setting_violation(domain, "rates", domain.profiles[0].rate_key, domain.limits[0] + 3, "tier_rate")


def _stack_setting(domain: Domain) -> _Violation:
    return _setting_violation(domain, "promotions", domain.profiles[0].stack_key,
                              not domain.stacking, "discount_percent")


def _rate_code(domain: Domain) -> _Violation:
    profile = domain.profiles[0]
    old = '    return rates.get(f"{market}_{tier}", 2)\n'
    new = (f"    bonus = 7 if (market, tier) == {(profile.market, profile.tier)!r} else 0\n"
           '    return rates.get(f"{market}_{tier}", 2) + bonus\n')
    return _code_violation(domain, "tier_rate", old, new, domain.key("rates", profile.rate_key))


def _stack_code(domain: Domain) -> _Violation:
    # With the default offer of zero this reversal changes no quote. The active overlay
    # supplies a nonzero offer and a member rate, which expose the violation.
    profile = domain.profiles[0]
    gate = 'settings.get(f"{market}_stack_enabled", False)'
    match = f"(market, category) == {(profile.market, profile.category)!r}"
    new_gate = f"{gate} and not {match}" if domain.stacking else f"{gate} or {match}"
    return _code_violation(domain, "discount_percent", f"    if {gate}:\n", f"    if {new_gate}:\n",
                           domain.key("rates", profile.rate_key), domain.key("promotions", profile.promo_key),
                           domain.key("promotions", profile.stack_key))


def _audit(seed: int, tokens: int, index: int, violations: list[_Violation]) -> Task:
    truth = sorted((entry.truth for entry in violations), key=lambda item: item["item"])
    return Task(f"synthdocs-t7-{index:02}", "T7", seed, tokens, _AUDIT_PROMPT, "readonly", k=len(truth),
                meta={"violations": [item["item"] for item in truth], "truth_items": truth,
                      "patch": [entry.patch for entry in violations]}, repo={"kind": "synthdocs"})


def _quote(seed: int, tokens: int, index: int, domain: Domain, profile: Profile, rng: Random) -> Task:
    unit_cents, units = rng.randint(385, 4_999), rng.randint(2, 11)
    route = domain.heading("checkout-profiles")
    rate = domain.key("rates", profile.rate_key)
    truth: list[Truth] = [{"item": route, "addresses": [route]}, {"item": rate, "addresses": [rate]}]
    if profile.promotion:
        offers = domain.key("promotions")
        truth.append({"item": offers, "addresses": [offers, domain.key("promotions", profile.promo_key),
                                                     domain.key("promotions", profile.stack_key)]})
    if domain.service_cents is not None:
        service = domain.key("service")
        truth.append({"item": service, "addresses": [service]})
    functions = ["tier_rate", "discount_percent", "quote"]
    if domain.service_cents is not None:
        functions.append("apply_service")
    for function in functions:
        symbol = domain.symbol(function)
        truth.append({"item": symbol, "addresses": [f"sym:{symbol}"]})
    prompt = (
        f"In the {domain.name} checkout, a customer uses the portal profile `{profile.label}` and "
        f"buys {units} units priced at {unit_cents} cents each. What total in cents does the current "
        "checkout return? Trace the product specification's profile, the deployment settings and "
        "the running implementation. Cite the source for each step. You may read files but may not execute code."
    )
    return Task(f"synthdocs-t8-{index:02}", "T8", seed, tokens, prompt, "readonly", k=len(truth),
                answer=domain.quote(profile, unit_cents, units),
                meta={"truth_items": truth, "input": {"domain": domain.name, "profile": profile.label,
                                                       "unit_cents": unit_cents, "units": units}},
                repo={"kind": "synthdocs"})


def make_tasks(seed: int, target_tokens: int, *, suite: str = "dev") -> list[Task]:
    """Generate task records without materializing a repository or running its code."""
    if suite == "cross":
        from .cross_tasks import make_cross_tasks

        return make_cross_tasks(seed, target_tokens)
    if suite != "dev":
        raise ValueError(f"Unknown SynthDocs suite {suite!r}")
    policies = domains(seed, target_tokens)
    first, second, third = policies[:3]
    mutations = [
        [_cap_setting(first), _stack_code(second)],
        [_rate_code(third), _stack_setting(first)],
        [_stack_code(first), _cap_setting(second), _stack_setting(third)],
        [_rate_code(first), _stack_code(third), _cap_setting(policies[-2])],
    ]
    tasks = [_audit(seed, target_tokens, index, entries) for index, entries in enumerate(mutations, 1)]
    rng = Random(seed ^ 0xC3A5)
    selected = (policies[0], policies[1], rng.choice(policies[2:]))
    routed = ((domain, profile) for domain in selected for profile in domain.profiles)
    tasks.extend(_quote(seed, target_tokens, index, domain, profile, rng)
                 for index, (domain, profile) in enumerate(routed, 1))
    return tasks
