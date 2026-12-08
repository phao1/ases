from ases.core import tools
from ases.index.codegraph import build
from ases.tokens import estimate


def test_read_symbol_and_search(tmp_path):
    (tmp_path / "tax.py").write_text("RATE = 7\ndef tax(amount):\n    return amount * RATE\n", encoding="utf-8", newline="\n")
    (tmp_path / "orders.py").write_text(
        "import tax\ndef total(amount):\n    return tax.tax(amount) + tax.RATE\n", encoding="utf-8", newline="\n"
    )
    graph = build(tmp_path)
    text = tools.read_symbol(graph, "orders.total")
    assert "# orders.total  (orders.py:2-3)" in text
    assert "return tax.tax(amount) + tax.RATE" in text
    assert "RATE = 7" in text and "tax.RATE @ tax.py:1" in text
    assert "tax.tax @ tax.py:2" in text and "def tax(amount)" in text
    assert estimate(tools.read_symbol(graph, "orders.total", max_tokens=10)) <= 10
    assert "orders.total" in tools.read_symbol(graph, "total")
    assert tools.grep(tmp_path, r"\bRATE\b") == (
        "3 matches in 2 files. Showing 1-3.\n"
        "orders.py:3: return tax.tax(amount) + tax.RATE\ntax.py:1: RATE = 7\n"
        "tax.py:3: return amount * RATE"
    )
    assert "No searchable paths matched path" in tools.grep(tmp_path, "RATE", path="*.txt")
    listing = tools.list_files(graph)
    assert listing.index("orders.py") < listing.index("tax.py")
    assert str(graph.files["orders.py"]) in listing


def test_pytest_returns_failure_locations_and_sees_edits(tmp_path):
    tests = tmp_path / "tests"
    tests.mkdir()
    file = tests / "test_total.py"
    file.write_text("def test_total():\n    assert 1 == 2\n", encoding="utf-8", newline="\n")
    failed = tools.run_tests(tmp_path)
    assert not failed.ok
    assert "tests/test_total.py::test_total" in failed.summary
    assert "tests/test_total.py:2" in failed.summary and "assert 1 == 2" in failed.summary
    assert estimate(failed.summary) <= 1500
    file.write_text("def test_total():\n    assert 1 == 1\n", encoding="utf-8", newline="\n")
    passed = tools.run_tests(tmp_path)
    assert passed.ok, passed.raw_tail


def test_calc_exact_integer_arithmetic():
    from ases.core.tools import calc
    assert calc("(4480 - 59) * 87 // 100") == "(4480 - 59) * 87 // 100 = 3846"
    assert calc("max(-7 // 2, -10) + abs(-3) % 2").endswith("= -3")
    for bad in ("__import__('os')", "1.5 * 2", "x + 1", "1 // 0", "2 ** 10"):
        assert calc(bad).startswith("calc error")
