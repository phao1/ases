"""Translate canonical source spans to the handoff recorder's address format."""

from bisect import bisect_left, bisect_right

from ases.core.handoff import Address as LogAddress
from ases.knowledge.address import Address
from ases.knowledge.headings import Span
from ases.knowledge.logs import is_log
from ases.knowledge.spans import SourceFile, covers


def region_source_address(path: str, *, extended: bool) -> Address:
    if extended and is_log(path):
        return Address("log", path, ("summary",))
    return Address("file", path)


def log_address(value: str) -> LogAddress:
    address = Address.parse(value)
    if address.kind == "symbol":
        return LogAddress.symbol(address.symbol)
    if address.kind == "lines":
        return LogAddress(address.path, address.start, address.end)
    if address.kind == "log" and address.start:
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


def template_locations(file: SourceFile) -> tuple[tuple[LogAddress, Span], ...]:
    offsets = file.offsets
    locations = [(LogAddress(file.virtual), (0, len(file.text)))]
    for i in range(1, len(offsets) - 1):
        value = str(Address("log", file.name, ("template", str(i))))
        locations.append((LogAddress(value), (offsets[i], offsets[i + 1])))
    return tuple(locations)


def source_addresses(file: SourceFile, spans: tuple[Span, ...]) -> tuple[LogAddress, ...]:
    if file.virtual:
        return tuple(address for address, span in template_locations(file) if covers(spans, (span,)))
    return log_spans(file.name, file.offsets, spans)
