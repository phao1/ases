from textwrap import dedent

import pytest

from ases.index.codegraph import CodeGraph, build
from ases.tokens import estimate


@pytest.fixture
def repo(tmp_path):
    sources = {
        "shop/__init__.py": '"""Sample shop."""',
        "shop/tax.py": '''
            """Sales tax rules."""
            RATE: int = 7

            def vat(amount: int) -> int:
                """Apply sales tax.
                This second line is not part of the summary.
                """
                return amount + RATE
        ''',
        "shop/cart.py": '''
            from . import tax
            from .tax import vat as levy
            from .tax import RATE as VAT_RATE

            RATE = 12

            class Cart:
                def price(self, amount):
                    return self.subtotal(amount) + tax.RATE + VAT_RATE

                def subtotal(self, amount):
                    return levy(amount) + RATE

            def compute(amount):
                return Cart().price(amount) + tax.vat(amount)

            def shadow(RATE):
                return RATE
        ''',
        "shop/nested/checkout.py": '''
            from ..cart import compute
            from shop import tax
            import shop.tax as t
            import shop.tax

            def entry(a):
                return local(a) + compute(a) + tax.vat(a) + t.vat(a) + shop.tax.vat(a)

            def local(a):
                from ..tax import RATE
                return a * RATE
        ''',
        "tests/test_checkout.py": 'assert True',
    }
    for name, source in sources.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(dedent(source).strip() + "\n", encoding="utf-8", newline="\n")
    return tmp_path


def test_symbols_and_locations(repo):
    graph = build(repo)
    assert set(graph.files) == {"shop/__init__.py", "shop/cart.py", "shop/tax.py",
                                "shop/nested/checkout.py"}
    assert "tests/test_checkout.py" in build(repo, include_tests=True).files
    sym = graph.definition("shop.tax.vat")
    assert (sym.kind, sym.file, sym.lineno, sym.end_lineno) == ("function", "shop/tax.py", 4, 8)
    assert sym.signature == "def vat(amount: int) -> int"
    assert sym.doc == "Apply sales tax."
    assert graph.source(sym.id).startswith("def vat(")
    assert graph.source(sym.id).endswith("return amount + RATE\n")
    assert sym.tokens == estimate(graph.source(sym.id))
    assert graph.symbols["shop.tax.RATE"].value == "7"
    assert graph.symbols["shop.cart.Cart"].kind == "class"
    assert graph.symbols["shop.cart.Cart.price"].kind == "method"
    assert graph.symbols["shop"].kind == "module"
    assert graph.module_symbols("shop.tax") == [graph.symbols["shop.tax.RATE"], sym]


def test_edges_keep_same_named_constants_separate(repo):
    graph = build(repo)
    assert graph.imports["shop.cart"] == {"shop.tax"}
    assert graph.imports["shop.nested.checkout"] == {"shop.tax", "shop.cart"}
    assert graph.callees("shop.nested.checkout.entry") == [
        "shop.cart.compute", "shop.nested.checkout.local", "shop.tax.vat"]
    assert graph.callees("shop.cart.compute") == ["shop.cart.Cart", "shop.tax.vat"]
    assert graph.callees("shop.cart.Cart.price") == ["shop.cart.Cart.subtotal"]
    assert graph.callees("shop.cart.Cart.subtotal") == ["shop.tax.vat"]
    assert graph.const_reads["shop.cart.Cart.price"] == {"shop.tax.RATE"}
    assert graph.const_reads["shop.cart.Cart.subtotal"] == {"shop.cart.RATE"}
    assert graph.consts_used("shop.cart.shadow") == []
    assert graph.const_reads["shop.nested.checkout.local"] == {"shop.tax.RATE"}
    assert graph.callers("shop.cart.compute") == ["shop.nested.checkout.entry"]
    assert graph.impact("shop.tax.vat") == [
        "shop.cart.Cart.price", "shop.cart.Cart.subtotal", "shop.cart.compute",
        "shop.nested.checkout.entry"]
    assert graph.unresolved_calls["shop.cart.compute"] == {"Cart().price"}


def test_queries_and_serialization(repo):
    graph = build(repo)
    assert graph.resolve("shop.tax.vat")[0] == "shop.tax.vat"
    assert graph.resolve("RATE") == ["shop.cart.RATE", "shop.tax.RATE"]
    assert graph.resolve("SUBTO") == ["shop.cart.Cart.subtotal"]
    assert graph.pagerank()["shop.tax"] > graph.pagerank()["shop.cart"]
    assert sum(graph.pagerank().values()) == pytest.approx(1)
    assert build(repo).to_json() == graph.to_json()
    assert CodeGraph.from_json(graph.to_json()) == graph
    path = repo / "index.json"
    graph.save(path)
    assert CodeGraph.load(path).source("shop.tax.vat") == graph.source("shop.tax.vat")
