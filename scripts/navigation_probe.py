"""Compare visible addresses in the first map on a fixed, embedded T2 development set."""

import json
import re
from pathlib import Path
from tempfile import TemporaryDirectory

from ases import tokens
from ases.bench.schema import read_tasks
from ases.bench.synth.embed import embed_tasks
from ases.bench.synth.tasks import prepare_workdir
from ases.core.orchestrator import build_index
from ases.core.query_navigation import prioritize


def main() -> None:
    path = Path(__file__).resolve().parents[1] / "bench/data/s0-900k/dev.jsonl"
    tasks = [task for task in read_tasks(path) if task.type == "T2"]
    with TemporaryDirectory() as folder:
        tasks = embed_tasks(tasks, 2_000_000, 7, Path(folder))
        repo = prepare_workdir(tasks[0], Path(folder) / "checkout")
        idx = build_index(repo, llm=None, run_id="probe", window=200_000, profile="knowledge")
        assert idx.knowledge
        print(json.dumps({"regions": len(idx.regions), "tasks": len(tasks),
                          "indexed_tokens": sum(idx.knowledge.graph.files.values()),
                          "map_max": idx.budgets.map_max}))
        for arm in ("on", "query"):
            entries = steps = total = used = 0
            for task in tasks:
                shown = idx.repo_map if arm == "on" else prioritize(idx, task.prompt).repo_map
                # Ground truth belongs only to the scorer. Match whole canonical addresses.
                chain = task.meta["chain"]
                entry, *rest = ["sym:shop." + sym for sym in (chain["entry"], *chain["steps"])]
                if any(addr not in idx.knowledge.graph.targets for addr in (entry, *rest)):
                    raise ValueError("A reference symbol has no indexed address")
                visible = set(re.findall(r"(?m)^  (sym:[^\s]+)", shown))
                entries += entry in visible
                steps += sum(addr in visible for addr in rest)
                total += len(rest)
                used += tokens.estimate(shown)
            print(json.dumps({"global_view": arm, "visible_entries": entries, "visible_chain_steps": steps,
                              "total_chain_steps": total, "map_tokens_sum": used}))


if __name__ == "__main__":
    main()
