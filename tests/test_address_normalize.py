"""Address normalization tolerance and reversibility (docs/22 §1)."""

import pytest

from ases.knowledge.address import Address


class AddressTest:
    @pytest.mark.parametrize(("raw", "canonical"), [
        ("  shop/a.py  ", "shop/a.py"),
        ("SYM:shop.a.quote", "sym:shop.a.quote"),
        ("Key:settings.json#refund.limit", "key:settings.json#refund.limit"),
        ("API:svc.yaml#/orders", "api:svc.yaml#/orders"),
        ("a.py:L01-02", "a.py:L1-2"),
        ("a.py:L10 - 42", "a.py:L10-42"),
        ("a.py:L10-L42", "a.py:L10-42"),
        ("a.py:L7", "a.py:L7-7"),
        ("a.py:10-42", "a.py:L10-42"),
        ("a%2Fb", "a/b"),
    ])
    def test_normalizes_near_miss_to_canonical(self, raw: str, canonical: str) -> None:
        address = Address.parse(raw)
        assert address.format() == canonical
        assert str(address) == canonical

    @pytest.mark.parametrize("raw", [
        "  shop/a.py  ", "SYM:shop.a.quote", "key:settings.json#refund.limit",
        "a.py:L01-02", "a.py:L10 - 42", "a.py:L7", "a%2Fb",
        "docs/rules.md#shipping/late-refunds", "sym:shop.a.quote",
    ])
    def test_round_trip_is_reversible(self, raw: str) -> None:
        first = Address.parse(raw)
        canonical = first.format()
        second = Address.parse(canonical)
        assert second == first
        assert second.format() == canonical

    @pytest.mark.parametrize("bad", [
        "", "../a.py", "/a.py", "a//b", "a.py:L10-2", "a.py:L0-2",
        "a.md#x//y", "a.md#", "sym:", "key:a.json", "key:a.json#a..b",
    ])
    def test_structurally_invalid_still_rejected(self, bad: str) -> None:
        with pytest.raises(ValueError):
            Address.parse(bad)
