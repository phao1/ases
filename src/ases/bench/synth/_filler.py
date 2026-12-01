"""Independent business helpers, local edit checks, and audit mutations."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from random import Random
from typing import Any, TypedDict

from ._model import Symbol


class FillerTestMeta(TypedDict):
    test_name: str
    target: str


@dataclass(frozen=True)
class HelperCheck:
    symbol: Symbol
    source: str
    fault: tuple[str, str]
    examples: tuple[tuple[str, int | bool | str], ...]

    @property
    def test_name(self) -> str:
        return f"test_{self.symbol.name}"

    def metadata(self) -> FillerTestMeta:
        return {"test_name": self.test_name, "target": self.symbol.qualified}

    def test_source(self, *, visible: bool) -> str:
        examples = self.examples[:1] if visible else self.examples
        assertions = "".join(
            f"    assert {self.symbol.qualified}({arguments}) == {result!r}\n"
            for arguments, result in examples
        )
        return f"def {self.test_name}() -> None:\n{assertions}"


def helper_checks(domains: dict[str, str], rng: Random) -> tuple[HelperCheck, ...]:
    batches, capacity, balance, code = rng.sample(list(domains), 4)
    batch_name = f"count_{domains[batches]}_batches"
    capacity_name = f"exceeds_{domains[capacity]}_capacity"
    balance_name = f"net_{domains[balance]}_units"
    code_name = f"normalize_{domains[code]}_code"
    return (
        HelperCheck(
            Symbol(batches, batch_name),
            f'def {batch_name}(units: int, batch_size: int) -> int:\n'
            '    """Count batches, including one for any partial batch."""\n'
            "    return (units + batch_size - 1) // batch_size\n",
            ("(units + batch_size - 1)", "(units + batch_size)"),
            (("12, 4", 3), ("5, 4", 2), ("0, 4", 0)),
        ),
        HelperCheck(
            Symbol(capacity, capacity_name),
            f'def {capacity_name}(units: int, capacity: int) -> bool:\n'
            '    """Return whether the units strictly exceed capacity."""\n'
            "    return units > capacity\n",
            ("units > capacity", "units >= capacity"),
            (("8, 8", False), ("9, 8", True), ("7, 8", False)),
        ),
        HelperCheck(
            Symbol(balance, balance_name),
            f'def {balance_name}(received: int, removed: int) -> int:\n'
            '    """Count units remaining after removals, with a minimum of zero."""\n'
            "    return max(0, received - removed)\n",
            ("received - removed", "received + removed"),
            (("13, 3", 10), ("2, 5", 0), ("8, 0", 8)),
        ),
        HelperCheck(
            Symbol(code, code_name),
            f'def {code_name}(code: str) -> str:\n'
            '    """Trim and uppercase a code, using hyphens for internal spaces."""\n'
            '    return code.strip().upper().replace(" ", "-")\n',
            ('replace(" ", "-")', 'replace(" ", "_")'),
            (("' a 42 '", "A-42"), ("'b-7'", "B-7"), ("'  us east '", "US-EAST")),
        ),
    )


def _totals(label: str, rng: Random) -> str:
    class_name = _class_name(label) + "Totals"
    return f'''@dataclass(frozen=True)
class {class_name}:
    """Amounts accumulated for reconciliation."""

    units: int
    subtotal_cents: int
    credits_cents: int = 0

    def net_cents(self) -> int:
        return self.subtotal_cents - self.credits_cents


def summarize_{label}(lines: list[tuple[int, int]]) -> {class_name}:
    """Summarize (quantity, unit price) pairs."""
    units = subtotal = 0
    for quantity, unit_price in lines:
        units += quantity
        subtotal += quantity * unit_price
    return {class_name}(units, subtotal)
'''


def _validator(label: str, rng: Random) -> str:
    return f'''def validate_{label}_reference(reference: str) -> bool:
    """Check the reference format used on exported records."""
    compact = reference.strip().replace("-", "")
    return 3 <= len(compact) <= {rng.randint(12, 24)} and compact.isalnum()
'''


def _formatter(label: str, rng: Random) -> str:
    return f'''def format_{label}_line(reference: str, amount_cents: int) -> str:
    """Display a reference alongside its signed decimal amount."""
    sign = "-" if amount_cents < 0 else ""
    whole, cents = divmod(abs(amount_cents), 100)
    return f"{{reference.strip().upper()}}: {{sign}}{{whole}}.{{cents:02d}}"
'''


def _limits(label: str, rng: Random) -> str:
    return f'''class {_class_name(label)}Limit:
    """Keep track of the limit for an amount with existing reservations."""

    def __init__(self, limit_cents: int = {rng.randint(50, 200) * 100}) -> None:
        self.limit_cents = limit_cents

    def remaining_cents(self, reserved_cents: int) -> int:
        return max(0, self.limit_cents - reserved_cents)

    def allows(self, amount_cents: int, *, reserved_cents: int = 0) -> bool:
        return 0 <= amount_cents <= self.remaining_cents(reserved_cents)
'''


def _quantities(label: str, rng: Random) -> str:
    return f'''def collect_{label}_quantities(lines: list[tuple[str, int]]) -> dict[str, int]:
    """Combine positive quantities by normalized reference."""
    totals: dict[str, int] = {{}}
    for reference, quantity in lines:
        if quantity > 0:
            key = reference.strip().upper()
            totals[key] = totals.get(key, 0) + quantity
    return totals
'''


def _class_name(label: str) -> str:
    return "".join(part.capitalize() for part in label.split("_"))


@dataclass(frozen=True)
class AuditMutation:
    old: str
    new: str
    witness: Callable[[Callable[..., Any]], object]

    def evaluate(self, source: str, symbol: Symbol) -> object:
        namespace: dict[str, Any] = {"__name__": __name__, "dataclass": dataclass}
        exec(compile(source, symbol.file, "exec", dont_inherit=True), namespace)
        return self.witness(namespace[symbol.name])


_DEFINITION = re.compile(r"^(?:def|class) (\w+)", re.MULTILINE)


@dataclass(frozen=True)
class FillerBlock:
    source: str
    mutations: tuple[AuditMutation, ...]

    def audit_change(self, module: str, mutation: AuditMutation) -> tuple[Symbol, str, str]:
        # Totals blocks define the record type before the helper that is audited.
        *_, definition = _DEFINITION.finditer(self.source)
        symbol = Symbol(module, definition[1])
        prelude, old = self.source[:definition.start()], self.source[definition.start():]
        if old.count(mutation.old) != 1:
            raise ValueError(f"Expected a unique audit mutation location in {symbol.qualified}")
        new = old.replace(mutation.old, mutation.new, 1)
        if mutation.evaluate(self.source, symbol) == mutation.evaluate(prelude + new, symbol):
            raise ValueError(f"Audit mutation did not change behavior in {symbol.qualified}")
        return symbol, old, new


_TEMPLATES = (_totals, _validator, _formatter, _limits, _quantities)
_AUDIT_MUTATIONS = {
    _totals: (
        AuditMutation("subtotal += quantity * unit_price", "subtotal += unit_price",
                      lambda summarize: summarize([(2, 125)]).subtotal_cents),
        AuditMutation("units += quantity", "units += 1",
                      lambda summarize: summarize([(2, 125)]).units),
        AuditMutation("subtotal += quantity * unit_price", "subtotal = quantity * unit_price",
                      lambda summarize: summarize([(1, 125), (2, 60)]).subtotal_cents),
    ),
    _validator: (
        AuditMutation("3 <= len(compact)", "3 < len(compact)", lambda validate: validate("A-B-C")),
        AuditMutation("compact.isalnum()", "compact.isalpha()", lambda validate: validate("A1BC")),
        AuditMutation('replace("-", "")', 'replace("_", "")', lambda validate: validate("AB-12")),
    ),
    _formatter: (
        AuditMutation("divmod(abs(amount_cents), 100)", "divmod(amount_cents, 100)",
                      lambda format_line: format_line("Ab-1", -125)),
        AuditMutation("amount_cents < 0", "amount_cents <= 0",
                      lambda format_line: format_line("Ab-1", 0)),
        AuditMutation("{cents:02d}", "{cents:d}", lambda format_line: format_line("Ab-1", 105)),
    ),
    _limits: (
        AuditMutation("self.limit_cents - reserved_cents", "reserved_cents - self.limit_cents",
                      lambda limit: limit(100).remaining_cents(30)),
        AuditMutation("max(0, self.limit_cents - reserved_cents)", "self.limit_cents - reserved_cents",
                      lambda limit: limit(100).remaining_cents(140)),
        AuditMutation("0 <= amount_cents <=", "0 <= amount_cents <",
                      lambda limit: limit(100).allows(70, reserved_cents=30)),
    ),
    _quantities: (
        AuditMutation("if quantity > 0:", "if quantity >= 0:",
                      lambda collect: collect([("Ab", 0)])),
        AuditMutation("key = reference.strip().upper()", "key = reference.strip()",
                      lambda collect: collect([(" Ab ", 2), ("AB", 3)])),
        AuditMutation("totals.get(key, 0) + quantity", "quantity",
                      lambda collect: collect([(" AB ", 2), ("AB", 3)])),
    ),
}

_SCOPES = (
    "daily", "weekly", "monthly", "quarterly", "annual", "retail", "wholesale",
    "outlet", "storefront", "member", "partner", "regional", "express", "priority",
    "deferred", "standard", "domestic", "international", "bulk", "direct",
)


def helper_block(subject: str, index: int, offset: int, rng: Random) -> FillerBlock:
    group, template_index = divmod(index, len(_TEMPLATES))
    cycle, scope = divmod(group, len(_SCOPES))
    label = f"{_SCOPES[scope]}_{subject}"
    if cycle:
        version, qualifier = divmod(cycle - 1, len(_SCOPES))
        label = f"{_SCOPES[qualifier]}_{label}"
        if version:
            label += f"_v{version + 1}"
    template = _TEMPLATES[(template_index + offset) % len(_TEMPLATES)]
    return FillerBlock(template(label, rng), _AUDIT_MUTATIONS[template])
