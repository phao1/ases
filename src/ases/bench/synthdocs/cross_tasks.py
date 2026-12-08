"""Build T7 and T8 answer keys for the cross-document suite."""

from random import Random

from ases.bench._patches import Patch
from ases.bench.schema import Task

from .cross_model import CAMPAIGNS, TIERS, Market, Route, markets
from .cross_repo import DOCUMENTS, IMPLEMENTATION, OVERLAYS, combine_source, handler, key, membership_table, symbol
from .tasks import Truth

_AUDIT = (
    "Audit live checkout for every supported portal profile on the release docket's current date. "
    "Apply the membership policy and the campaign policy together, including applicable market amendments "
    "and corrections. Trace the selected deployment overlays and the behavior of the running checkout. "
    "Exclude draft, withdrawn, future and deprecated material. List each responsible setting key or "
    "function once. If a compliant setting is applied incorrectly, name the function that changes its effect. "
    "You may read files but may not execute code."
)


def _setting(market: Market) -> tuple[Patch, Truth]:
    release, _ = market.decision()
    address = key(release.key, "membership", TIERS[market.protected_tier])
    return ({"file": OVERLAYS, "old": membership_table(market, release),
             "new": membership_table(market, release, rate=release.cap + 3)},
            {"item": address, "addresses": [address, *DOCUMENTS, f"sym:{symbol('checkout_terms')}"]})


def _function(market: Market) -> tuple[Patch, Truth]:
    release, _ = market.decision()
    name = symbol(handler(market))
    campaign = CAMPAIGNS[market.primary.campaign]
    return ({"file": IMPLEMENTATION, "old": combine_source(market), "new": combine_source(market, invert=True)},
            {"item": name, "addresses": [f"sym:{name}", *DOCUMENTS, key(release.key)]})


def _audit(seed: int, target: int, number: int, territories: tuple[Market, ...], rng: Random) -> Task:
    count = number + 2
    settings = count // 2
    selected = rng.sample(territories, count)
    mutations = [_setting(m) for m in selected[:settings]] + [_function(m) for m in selected[settings:]]
    patches, items = zip(*mutations, strict=True)
    truth = sorted(items, key=lambda item: item["item"])
    return Task(f"cross-{seed}-t7-{number:02d}", "T7", seed, target, _AUDIT, "readonly", k=count,
                meta={"family": "cross", "violations": [item["item"] for item in truth], "truth_items": truth,
                      "patch": list(patches), "hops": len(truth[0]["addresses"]), "min_regions": 3},
                repo={"kind": "synthdocs", "suite": "cross"})


def _quote(seed: int, target: int, number: int, market: Market, route: Route, rng: Random) -> Task:
    unit, units = rng.randrange(3_000_000, 9_000_000), rng.randrange(2, 12)
    release, _ = market.decision()
    overlay = key(release.key)
    quote = symbol("quote")
    truth: list[Truth] = [{"item": address, "addresses": [address]} for address in DOCUMENTS]
    truth.extend([
        {"item": overlay, "addresses": [overlay, key(release.key, "membership", TIERS[route.tier]),
                                        key(release.key, CAMPAIGNS[route.campaign]), key(release.key, "settlement")]},
        {"item": quote, "addresses": [f"sym:{quote}", f"sym:{symbol('checkout_terms')}",
                                      f"sym:{symbol('discount_percent')}", f"sym:{symbol(handler(market))}",
                                      f"sym:{symbol('DEFAULT_HANDLING')}"]},
    ])
    prompt = (f"On the current release docket, a customer uses the portal profile `{route.name}` and buys {units} units "
              f"priced at {unit} cents each. What amount in cents does live checkout return? Trace the applicable "
              "policy decisions, how the profile and written release label reach the implementation, and the "
              "effective rates and settlement. Cite the source for each step. You may read files but may not execute code.")
    return Task(f"cross-{seed}-t8-{number:02d}", "T8", seed, target, prompt, "readonly", k=len(truth),
                answer=market.quote(route, unit, units),
                meta={"family": "cross", "truth_items": truth, "hops": len(truth), "min_regions": 3,
                      "input": {"profile": route.name, "unit_cents": unit, "units": units}},
                repo={"kind": "synthdocs", "suite": "cross"})


def make_cross_tasks(seed: int, target: int) -> list[Task]:
    if target <= 0:
        raise ValueError("target_tokens must be positive")
    tasks = []
    for repo_seed in range(seed, seed + 4):
        territories = markets(repo_seed)
        rng = Random(repo_seed ^ 0xC025)
        tasks.extend(_audit(repo_seed, target, i, territories, rng) for i in range(1, 5))
        for i, market in enumerate(territories, 1):
            route = rng.choice([r for r in market.routes if not r.enrolled]) if i in {2, 5} else market.primary
            tasks.append(_quote(repo_seed, target, i, market, route, rng))
    return tasks
