from ases.index.codegraph import build
from ases.index.repomap import render
from ases.tokens import estimate


def test_map_degrades_low_rank_modules_first_and_respects_budget(tmp_path):
    (tmp_path / "core.py").write_text("def compute(amount: int) -> int:\n    return amount * 7\n", encoding="utf-8", newline="\n")
    (tmp_path / "worker.py").write_text(
        "import core\n"
        "def calculate_with_tax(amount: int, country: str) -> int:\n"
        "    return core.compute(amount)\n"
        "def _private():\n    pass\n", encoding="utf-8", newline="\n"
    )
    graph = build(tmp_path)
    cards = {"core.py": "Price arithmetic.", "worker.py": "Uses tax rules."}
    full = render(graph, cards)
    assert "## core.py" in full and cards["core.py"] in full
    assert "def calculate_with_tax(amount: int, country: str) -> int" in full
    assert "_private" not in full and "return amount *" not in full
    degraded = render(graph, cards, budget_tokens=estimate(full) - 1)
    assert "def compute(amount: int) -> int" in degraded
    assert "\ncalculate_with_tax" in degraded and "country: str" not in degraded
    for budget in (0, 1, 2, 12, 40, 80, 3500):
        result = render(graph, cards, budget_tokens=budget)
        assert estimate(result) <= budget
        assert render(graph, cards, budget_tokens=budget) == result
