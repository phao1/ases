"""Build the 900K and 10M SynthShop indexes without calling an LLM."""

from pathlib import Path
from time import perf_counter

from ases import tokens
from ases.bench.schema import read_tasks, write_jsonl
from ases.bench.synth.embed import embed_tasks, embedded_repo
from ases.bench.synth.tasks import make_tasks
from ases.core.orchestrator import Budgets, SWEEP_MIN_REGIONS, region_directory
from ases.core.sweep import Candidate, lead_batches
from ases.index import codegraph, partition, repomap

WINDOW = 200_000
BASE = 900_000
TARGET = 10_000_000
SEED = 4004
EMBED_SEED = 7
DUMMY_ANSWER_TOKENS = 1000


def measure(label: str, repo: Path) -> None:
    budgets = Budgets.for_window(WINDOW)
    start = perf_counter()
    graph = codegraph.build(repo)
    repomap.render(graph, budget_tokens=budgets.map_max)
    indexed = perf_counter()
    regions = partition.regions(graph, budgets.region_cap)
    partitioned = perf_counter()
    directory, _ = region_directory(regions, budgets.map_max // 2)
    batches = 0
    if len(regions) > SWEEP_MIN_REGIONS:
        dummy = "data " * (int(DUMMY_ANSWER_TOKENS * tokens.CHARS_PER_TOKEN) // 5)
        answers = [Candidate(dummy, (f"{r.files[0]}:1",), (r.id,)) for r in regions]
        batches = sum(payload is not None for _, payload in lead_batches(answers, WINDOW))
    print(f"{label} tokens={sum(graph.files.values()):,} files={len(graph.files):,} regions={len(regions)} "
          f"index_seconds={indexed - start:.3f} partition_seconds={partitioned - indexed:.3f} "
          f"region_directory_tokens={tokens.estimate(directory):,} sweep_batches={batches}", flush=True)


def main() -> None:
    work = Path(__file__).resolve().parents[1] / "runs" / "scale"
    base_path = work / "base.jsonl"
    if base_path.is_file():
        base_tasks = read_tasks(base_path)
    else:
        base_tasks = make_tasks(SEED, BASE, work)
        write_jsonl(base_path, base_tasks)
    tasks = embed_tasks(base_tasks, TARGET, EMBED_SEED, work)
    write_jsonl(work / "embedded.jsonl", tasks)
    task = tasks[0]
    assert task.embedding is not None
    base_repo = work / "repos" / f"{task.repo_seed}-{task.embedding.base_tokens}"
    measure("900K", base_repo)
    measure("10M", embedded_repo(work, task.repo_seed, task.repo_tokens, task.embedding))


if __name__ == "__main__":
    main()
