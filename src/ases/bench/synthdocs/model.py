"""Seeded domain contracts shared by the repository and task generators."""

from dataclasses import dataclass
from random import Random

from ases.bench.synth.generator import _DOMAINS
from ases.knowledge.address import Address

_MARKETS = ("eu", "uk", "na", "apac", "latam")
_TIERS = ("silver", "gold", "partner", "plus")
_CATEGORIES = ("featured", "essentials", "digital", "seasonal")
_PROFILE_NAMES = ("Harbor", "Meadow", "Juniper", "Beacon", "Orchard", "Cedar", "Summit", "Aster")


@dataclass(frozen=True)
class Profile:
    label: str
    market: str
    tier: str
    category: str
    promotion: bool

    @property
    def rate_key(self) -> str:
        return f"{self.market}_{self.tier}"

    @property
    def promo_key(self) -> str:
        return f"{self.market}_{self.category}"

    @property
    def stack_key(self) -> str:
        return f"{self.market}_stack_enabled"


@dataclass(frozen=True)
class Domain:
    name: str
    suffix: str
    profiles: tuple[Profile, Profile]
    limits: tuple[int, int]
    rates: tuple[int, int]
    promotions: tuple[int, int]
    stacking: bool
    service_cents: int | None
    rounding_cents: int

    @property
    def contract(self) -> str:
        return f"docs/{self.name}/spec.md"

    @property
    def config(self) -> str:
        return f"config/{self.name}.{self.suffix}"

    @property
    def code(self) -> str:
        return f"shop/{self.name}_pricing.py"

    @property
    def section(self) -> str:
        return f"{self.name}-product-specification"

    def rule_id(self, rule: str) -> str:
        return f"{self.name.upper()}-{rule}"

    def heading(self, slug: str) -> str:
        return str(Address("heading", self.contract, (self.section, slug)))

    def key(self, *keys: str) -> str:
        return str(Address("key", self.config, keys))

    def symbol(self, function: str) -> str:
        return f"shop.{self.name}_pricing.{function}"

    def settings(self) -> dict[str, dict[str, int | bool]]:
        settings = {
            "rates": {p.rate_key: rate for p, rate in zip(self.profiles, self.rates, strict=True)},
            "promotions": {
                **{p.promo_key: rate for p, rate in zip(self.profiles, self.promotions, strict=True)},
                self.profiles[0].stack_key: self.stacking,
                self.profiles[1].stack_key: not self.stacking,
            },
        }
        if self.service_cents is not None:
            settings["service"] = {"fee_cents": self.service_cents, "round_to_cents": self.rounding_cents}
        return settings

    def quote(self, profile: Profile, unit_cents: int, units: int) -> int:
        index = self.profiles.index(profile)
        rate = self.rates[index]
        if profile.promotion:
            promo = self.promotions[index]
            stack = self.stacking if index == 0 else not self.stacking
            rate = rate + promo if stack else max(rate, promo)
        subtotal = unit_cents * units
        total = subtotal - subtotal * rate // 100
        if self.service_cents is not None:
            total += self.service_cents
            total = -(-total // self.rounding_cents) * self.rounding_cents
        return total


def domains(seed: int, target_tokens: int) -> tuple[Domain, ...]:
    if target_tokens <= 0:
        raise ValueError("target_tokens must be positive")
    rng = Random(seed)
    names = rng.sample(list(_DOMAINS), min(len(_DOMAINS), 3 + target_tokens // 25_000))
    result = []
    for i, name in enumerate(names):
        primary, secondary = rng.sample(_MARKETS, 2)
        first, second = rng.sample(_PROFILE_NAMES, 2)
        cap = rng.randint(12, 18)
        other_cap = rng.randint(21, 26)
        result.append(Domain(
            name, ("json", "toml", "ini")[i % 3],
            (Profile(first, primary, rng.choice(_TIERS), rng.choice(_CATEGORIES), True),
             Profile(second, secondary, rng.choice(_TIERS), rng.choice(_CATEGORIES), False)),
            (cap, other_cap), (cap - rng.randint(1, 3), other_cap - rng.randint(1, 3)),
            (rng.randint(3, 8), rng.randint(3, 8)), stacking=bool(i % 2),
            service_cents=rng.randint(19, 115) if i % 3 else None, rounding_cents=rng.choice((5, 10)),
        ))
    return tuple(result)
