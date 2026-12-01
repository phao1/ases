"""Render the most informative repository map that fits in the prompt."""

from ases import tokens
from ases.index.codegraph import CodeGraph


def render(graph: CodeGraph, cards: dict[str, str] | None = None, budget_tokens: int = 3500) -> str:
    ranks = graph.pagerank()
    blocks = {}
    priorities = {}
    for module in graph.symbols.values():
        if module.kind != "module":
            continue
        path = module.file
        header = f"## {path} (~{graph.files[path]} tok)"
        card = (cards or {}).get(path, "")
        base = f"{header}\n{card}" if card else header
        public = sorted((s for s in graph.module_symbols(module.id)
                         if s.kind in {"class", "function"} and s.id.rpartition(".")[0] == module.id
                         and not s.id.split(".")[-1].startswith("_")), key=lambda s: s.lineno)
        blocks[path] = ["\n".join([base, *(s.signature for s in public)]),
                        "\n".join([base, *(s.id.split(".")[-1] for s in public)]), base]
        priorities[path] = ranks.get(module.id, 0)
    levels = dict.fromkeys(sorted(blocks), 0)
    by_rank = sorted(blocks, key=lambda p: (priorities[p], p))

    def assemble() -> str:
        return "\n\n".join(blocks[path][level] for path, level in levels.items())

    result = assemble()
    for level in (1, 2):
        for path in by_rank:
            if tokens.estimate(result) <= budget_tokens:
                return result
            levels[path] = level
            result = assemble()
    # When even the cards exceed the budget, prioritize the highest-ranked modules.
    if tokens.estimate(result) > budget_tokens:
        result = "\n\n".join(blocks[p][2] for p in sorted(blocks, key=lambda p: (-priorities[p], p)))
    return tokens.truncate_to(result, budget_tokens)
