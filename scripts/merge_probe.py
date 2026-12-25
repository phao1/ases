"""Check item bindings for the *known* dev references. No model or solver is given these labels."""

from __future__ import annotations

import json
import re
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory

from ases import config
from ases.bench._patches import apply_patches
from ases.bench.schema import read_tasks
from ases.bench.synthdocs.cross_repo import IMPLEMENTATION, sources
from ases.core.item_proof import item_blocks, proof_address
from ases.index import codegraph
from ases.knowledge.spans import SourceReader


def probe() -> dict[str, int]:
    tasks = read_tasks(config.REPO_ROOT / "bench/data/synthdocs/cross/tasks.jsonl")
    counts: Counter[str] = Counter()
    for task in tasks:
        if task.type != "T7":
            continue
        counts["tasks"] += 1
        with TemporaryDirectory() as directory:
            root = Path(directory)
            # Render the original policy, overlays and code. Skip the filler shards.
            for name, text in sources(task.repo_seed, task.repo_tokens):
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text, encoding="utf-8", newline="\n")
                if name == IMPLEMENTATION:
                    break
            apply_patches(root, task.meta["patch"], label=task.id)
            reader = SourceReader(root, codegraph.build(root))
            for truth in task.meta["truth_items"]:
                counts["items"] += 1
                blocks = item_blocks(reader, truth["item"], [tuple(truth["addresses"])], 195_000)
                if not blocks:
                    continue
                anchor = blocks[0]
                counts["key" if anchor.address.startswith("key:") else "symbol"] += 1
                counts["with_witnesses"] += set(truth["addresses"]) <= {block.address for block in blocks}
                for row in anchor.text.splitlines()[1:]:
                    hit = re.fullmatch(r"\s*(\d+)\| (.*)", row)
                    if not hit or not any(c.isalnum() for c in hit[2]):
                        continue
                    line, quote = int(hit[1]), hit[2]
                    counts["rows"] += 1
                    counts["matched"] += proof_address(anchor, line, quote) is not None
                    counts["mutated_accepted"] += proof_address(anchor, line, quote + "0") is not None
    return dict(counts)


if __name__ == "__main__":
    print(json.dumps(probe(), sort_keys=True))
