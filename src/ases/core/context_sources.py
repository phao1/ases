"""Translate canonical source spans to the handoff recorder's address format."""

from bisect import bisect_left, bisect_right

from ases.core.handoff import Address as LogAddress
from ases.knowledge.address import Address
from ases.knowledge.headings import Span
from ases.knowledge.spans import SourceFile


def log_address(value: str) -> LogAddress:
    address = Address.parse(value)
    if address.kind == "symbol":
        return LogAddress.symbol(address.symbol)
    if address.kind == "lines":
        return LogAddress(address.path, address.start, address.end)
    return LogAddress(address.path if address.kind == "file" else value)


def log_spans(name: str, offsets: list[int] | tuple[int, ...], spans: tuple[Span, ...]) -> tuple[LogAddress, ...]:
    addresses = []
    for start, end in spans:
        first = bisect_left(offsets, start) + 1
        last = bisect_right(offsets, end) - 1
        if first <= last:
            addresses.append(LogAddress(name, first, last))
    return tuple(addresses)
