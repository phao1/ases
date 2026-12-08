"""Generate short file descriptions, cached by source content."""

import hashlib
from io import StringIO
from pathlib import Path
from tempfile import NamedTemporaryFile

from ases import tokens
from ases.gateway.client import LLMClient
from ases.index.codegraph import CodeGraph
from ases.java_source import decode_java, normalize_newlines


def _chunks(parts: list[str], limit: int) -> list[str]:
    """Pack top-level definitions in order, splitting even one oversized definition."""
    chunks = []
    current = ""
    for part in parts:
        if current and tokens.estimate(current + part) > limit:
            chunks.append(current)
            current = ""
        while tokens.estimate(part) > limit:
            piece = tokens.truncate_to(part, limit, marker="")
            chunks.append(piece)
            part = part[len(piece):]
        current += part
    if current or not chunks:
        chunks.append(current)
    return chunks


def build_cards(graph: CodeGraph, llm: LLMClient, *, run_id: str, window: int,
                cache_dir: Path, max_words: int = 60) -> dict[str, str]:
    if max_words < 1:
        raise ValueError("max_words must be positive")
    output = min(300, max_words * 4, window // 5)
    cache_dir.mkdir(parents=True, exist_ok=True)
    cards = {}
    for module in sorted((s for s in graph.symbols.values() if s.kind == "module"), key=lambda s: s.file):
        path = module.file
        java = path.endswith(".java")
        public = "classes and methods" if java else "functions"
        system = ("You summarize source files for a code map. Describe the responsibility, key public "
                  f"{public}, constants and branches in at most {max_words} words.")
        content = (graph.root / path).read_bytes()
        cached = cache_dir / (hashlib.sha256(b"java\0" + content if java else content).hexdigest() + ".txt")
        if cached.exists():
            cards[path] = " ".join(cached.read_text(encoding="utf-8").split()[:max_words])
            continue
        source = normalize_newlines(decode_java(content)[0]) if java else content.decode("utf-8", errors="replace")
        prefix = f"File: {path}\n"
        merge = f"Combine the following notes for {path} into one file card:\n"
        limit = window - output - tokens.estimate(system) - max(map(tokens.estimate, (prefix, merge))) - 8
        # Even the smallest merge must fit two non-empty notes and their separators.
        if limit < 8:
            raise ValueError("Window too small for the card instructions")

        def summarize(prompt: str) -> str:
            assert tokens.estimate(system) + tokens.estimate(prompt) + output <= window
            response = llm.chat([{"role": "system", "content": system}, {"role": "user", "content": prompt}],
                                run_id=run_id, window=window, max_tokens=output)
            return " ".join(response.text.split()[:max_words])

        lines = StringIO(source).readlines() if java else source.splitlines(keepends=True)
        kinds = {"class", "method"} if java else {"class", "function"}
        starts = sorted({0, len(lines)} | {s.lineno - 1 for s in graph.module_symbols(module.id)
                                           if s.kind in kinds})
        parts = ["".join(lines[i:j]) for i, j in zip(starts, starts[1:])]
        # Reserve the usual 1500 tokens for instructions/output on normal windows.
        chunk_limit = min(limit, window - 1500) if window > 1500 else limit
        notes = [summarize(prefix + chunk) for chunk in _chunks(parts, chunk_limit)]
        while len(notes) > 1:
            # Ensure that at least two intermediate notes always fit together.
            pieces = [tokens.truncate_to(n, max(1, limit // 2 - 2), marker="") + "\n" for n in notes]
            notes = [summarize(merge + chunk) for chunk in _chunks(pieces, limit)]
        cards[path] = notes[0]
        with NamedTemporaryFile("w", dir=cache_dir, encoding="utf-8", delete=False) as tmp:
            tmp.write(cards[path])
        Path(tmp.name).replace(cached)
    return cards
