"""Seed the markets, dated decisions and checkout inputs for the cross suite."""

from dataclasses import dataclass
from datetime import date, timedelta
from itertools import product
from random import Random

MARKETS = {"Breakwater": "uk", "Canopy": "br", "Estuary": "eu", "Highland": "na", "Mesa": "au",
           "Meridian": "jp", "Reef": "sg", "Wayfarer": "za"}
TIERS = {"Select": "standard", "Signature": "priority"}
CATEGORIES = {"Studio": "equipment", "Workshop": "supplies"}
CAMPAIGNS = {"First Light": "cedar", "Open House": "alder", "Silver Ribbon": "elm", "Blue Hour": "yew"}
DEFAULT_HANDLING = 47


@dataclass(frozen=True)
class Release:
    label: str
    key: str
    cap: int
    member_gap: int
    offers: tuple[int, ...]
    fee: int | None
    quantum: int


@dataclass(frozen=True)
class Amendment:
    name: str
    date: date
    status: str
    release: Release
    hold: bool


@dataclass(frozen=True)
class Erratum:
    name: str
    amends: str
    date: date
    status: str
    release: Release
    clearance: bool


@dataclass(frozen=True)
class Route:
    name: str
    tier: str
    category: str
    campaign: str
    enrolled: bool


@dataclass(frozen=True)
class Market:
    name: str
    protected_tier: str
    day: date
    baseline: Release
    amendments: tuple[Amendment, ...]
    errata: tuple[Erratum, ...]
    routes: tuple[Route, ...]

    @property
    def code(self) -> str:
        return MARKETS[self.name]

    @property
    def primary(self) -> Route:
        return next(route for route in self.routes if route.enrolled)

    def releases(self) -> tuple[Release, ...]:
        return (self.baseline, *(a.release for a in self.amendments), *(e.release for e in self.errata))

    def decision(self) -> tuple[Release, bool]:
        amendments = [a for a in self.amendments if a.status == "approved" and a.date <= self.day]
        if not amendments:
            return self.baseline, True
        current = max(amendments, key=lambda a: a.date)
        corrections = [e for e in self.errata if e.amends == current.name and e.status == "approved"
                       and current.date <= e.date <= self.day]
        if corrections:
            corrected = max(corrections, key=lambda e: e.date)
            return corrected.release, not current.hold or corrected.clearance
        return current.release, not current.hold

    def stack(self, release: Release, route: Route) -> bool:
        effective, cleared = self.decision()
        return route.enrolled and (release != effective or cleared)

    def rate(self, release: Release, tier: str) -> int:
        return release.cap - release.member_gap if tier == self.protected_tier else release.cap + 3

    def quote(self, route: Route, unit: int, units: int) -> int:
        release, _ = self.decision()
        member = self.rate(release, route.tier)
        offer = release.offers[list(CAMPAIGNS).index(route.campaign)]
        percent = member + offer if self.stack(release, route) else max(member, offer)
        subtotal = unit * units
        total = subtotal - subtotal * percent // 100
        total += DEFAULT_HANDLING if release.fee is None else release.fee
        return (total + release.quantum - 1) // release.quantum * release.quantum


def markets(seed: int) -> tuple[Market, ...]:
    rng = Random(seed)
    day = date(2027, 5, 15) + timedelta(days=rng.randrange(8))
    result = []
    for i, name in enumerate(rng.sample(list(MARKETS), 6)):
        labels = iter(rng.sample(("Compass", "Sparrow", "Lark", "Beacon", "Orchid", "Willow",
                                  "Clover", "Juniper", "Lantern", "Dahlia"), 6))
        codes = iter(rng.sample(range(11, 99), 6))
        tier, category = rng.choice(list(TIERS)), rng.choice(list(CATEGORIES))
        caps = iter(rng.sample(range(9, 28), 6))

        def release(version: int) -> Release:
            return Release(f"{name} {next(labels)}", f"{MARKETS[name]}_r{next(codes)}", next(caps),
                           rng.randint(1, 3), tuple(rng.sample(range(3, 17), 4)),
                           rng.randint(73, 219) if (i + version) % 2 else None, rng.choice((5, 10, 20)))

        baseline, older, local, revised, superseded, draft = (release(version) for version in range(6))
        first = Amendment(f"A-{MARKETS[name]}-a", day - timedelta(days=16),
                          "draft" if i in {0, 4} else "approved", older, False)
        second = Amendment(f"A-{MARKETS[name]}-b", day + timedelta(days=4 if i == 0 else -6),
                           "withdrawn" if i == 4 else "approved", local, i != 3)
        corrections = (
            Erratum(f"E-{MARKETS[name]}-a", second.name, day + timedelta(days=3 if i == 1 else -2),
                    "withdrawn" if i == 5 else "approved", revised, i == 2),
            Erratum(f"E-{MARKETS[name]}-b", first.name, day, "approved", superseded, True),
            Erratum(f"E-{MARKETS[name]}-c", second.name, day, "draft", draft, False),
        )
        labels = rng.sample(("Harbor", "Meadow", "Summit", "Aster", "Birch", "Cove"), 4)
        routes = tuple(Route(f"{name} {label}", use_tier, use_category, campaign,
                             (use_tier, use_category) == (tier, category))
                       for (use_tier, use_category), label, campaign in zip(
                           product(TIERS, CATEGORIES), labels, rng.sample(list(CAMPAIGNS), 4), strict=True))
        result.append(Market(name, tier, day, baseline, (first, second), corrections, routes))
    return tuple(result)
