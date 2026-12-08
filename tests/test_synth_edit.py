from collections import Counter
from pathlib import Path

import pytest

from ases import cli
from ases.bench._patches import apply_patches
from ases.bench.grade import grade
from ases.bench.schema import read_tasks, write_jsonl
from ases.bench.synth.edit_tasks import EDIT_SEED, EDIT_TOKENS, make_edit_tasks
from ases.bench.synth.tasks import prepare_workdir


@pytest.fixture(scope="module")
def suite(tmp_path_factory):
    work = tmp_path_factory.mktemp("edit-suite")
    return work, make_edit_tasks(EDIT_SEED, 60_000, work, base_tokens=8_000)


def test_small_edit_suite_is_byte_reproducible(suite, tmp_path):
    work, tasks = suite
    write_jsonl(tmp_path / "first.jsonl", tasks)
    other = tmp_path / "another"
    again = make_edit_tasks(EDIT_SEED, 60_000, other, base_tokens=8_000)
    write_jsonl(tmp_path / "again.jsonl", again)
    assert (tmp_path / "first.jsonl").read_bytes() == (tmp_path / "again.jsonl").read_bytes()
    cached = next((work / "repos").glob("*-edit"))
    replicated = next((other / "repos").glob("*-edit"))
    files = sorted(path.relative_to(cached) for path in cached.rglob("*") if path.is_file())
    assert all((cached / path).read_bytes() == (replicated / path).read_bytes() for path in files)


@pytest.mark.parametrize("kind", ["T1", "T3", "T4"])
def test_small_edit_tasks_need_the_reference_patch(suite, kind):
    work, tasks = suite
    task = next(task for task in tasks if task.type == kind)
    repo = prepare_workdir(task, work / task.id)
    passed, detail = grade(task, "", repo)
    assert not passed and "tests/_hidden/" in detail
    apply_patches(repo, task.meta["reference_patch"], label=task.id)
    passed, detail = grade(task, "", repo)
    assert passed, detail
    if kind == "T3":
        # Each independently rolled-back call site must break its own hidden
        # test, including calls through aliases, re-exports and keyword args.
        sites = {site["file"]: site["symbol"].split(".")[-1] for site in task.meta["call_sites"]}
        for patch in task.meta["reference_patch"][1:]:
            undo = {"file": patch["file"], "old": patch["new"], "new": patch["old"]}
            apply_patches(repo, [undo], label=task.id)
            passed, detail = grade(task, "", repo)
            assert not passed and f"::test_{sites[patch['file']]}" in detail
            apply_patches(repo, [patch], label=task.id)


def test_checked_in_suite_has_distributed_call_sites():
    tasks = read_tasks(Path("bench/data/s0-900k-edit/dev.jsonl"))
    assert Counter(task.type for task in tasks) == {"T1": 8, "T3": 8, "T4": 8}
    assert len({task.id for task in tasks}) == 24
    assert all((task.repo_seed, task.repo_tokens, task.embedding.seed) == (EDIT_SEED, EDIT_TOKENS, EDIT_SEED)
               for task in tasks)
    for task in tasks:
        if task.type != "T3":
            continue
        sites = task.meta["call_sites"]
        assert len({site["file"] for site in sites}) == 8
        assert len({str(Path(site["file"]).parent) for site in sites}) >= 6
        assert {"import alias", "re-export", "aliased re-export", "keyword arguments"} <= {
            site["style"] for site in sites
        }


def test_bench_check_runs_original_and_reference(suite, tmp_path, capsys):
    _, tasks = suite
    path = tmp_path / "one.jsonl"
    write_jsonl(path, tasks[:1])
    assert cli.main(["bench", "check", "--tasks", str(path)]) == 0
    assert "1/1 edit tasks verified" in capsys.readouterr().out
