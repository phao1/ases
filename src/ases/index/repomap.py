"""Render the most informative repository map that fits in the prompt."""

from collections import defaultdict

from ases import tokens
from ases.index.codegraph import CodeGraph, Symbol


def render(graph: CodeGraph, cards: dict[str, str] | None = None, budget_tokens: int = 3500) -> str:
    ranks = graph.pagerank()
    blocks = {}
    priorities = {}
    public_by_file: dict[str, list[Symbol]] = defaultdict(list)
    for symbol in graph.symbols.values():
        if symbol.file in graph.java_packages:
            if symbol.kind in {"class", "method"}:
                public_by_file[symbol.file].append(symbol)
        elif symbol.kind in {"class", "function"} and not symbol.id.rpartition(".")[2].startswith("_"):
            public_by_file[symbol.file].append(symbol)
    for module in graph.symbols.values():
        if module.kind != "module":
            continue
        path = module.file
        header = f"## {path} (~{graph.files[path]} tok)"
        card = (cards or {}).get(path, "")
        base = f"{header}\n{card}" if card else header
        if path in graph.java_packages:
            public = sorted(public_by_file[path], key=lambda s: (s.lineno, s.id))
            signatures = [f"{s.id} — {s.signature}" for s in public]
            names = [s.id for s in public]
        else:
            public = sorted((s for s in public_by_file[path] if s.id.rpartition(".")[0] == module.id),
                            key=lambda s: (s.lineno, s.id))
            signatures = [s.signature for s in public]
            names = [s.id.split(".")[-1] for s in public]
        blocks[path] = ["\n".join([base, *signatures]), "\n".join([base, *names]), base]
        priorities[path] = ranks.get(module.id, 0)
    levels = dict.fromkeys(sorted(blocks), 0)
    by_rank = sorted(blocks, key=lambda p: (priorities[p], p))
    sizes = {path: [(len(text), tokens.cjk_count(text)) for text in alternatives]
             for path, alternatives in blocks.items()}
    chars = 2 * max(0, len(blocks) - 1) + sum(counts[0][0] for counts in sizes.values())
    cjk = sum(counts[0][1] for counts in sizes.values())

    def assemble() -> str:
        return "\n\n".join(blocks[path][level] for path, level in levels.items())

    for level in (1, 2):
        for path in by_rank:
            if tokens.estimate_counts(chars, cjk) <= budget_tokens:
                return assemble()
            previous_chars, previous_cjk = sizes[path][levels[path]]
            next_chars, next_cjk = sizes[path][level]
            chars += next_chars - previous_chars
            cjk += next_cjk - previous_cjk
            levels[path] = level
    # When even the cards exceed the budget, prioritize the highest-ranked modules.
    if tokens.estimate_counts(chars, cjk) > budget_tokens:
        result = "\n\n".join(blocks[p][2] for p in sorted(blocks, key=lambda p: (-priorities[p], p)))
        return tokens.truncate_to(result, budget_tokens)
    return assemble()
