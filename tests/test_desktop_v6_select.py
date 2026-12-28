"""Offline selection uses applied sources, independent seeds and no solver."""

from hashlib import sha256
import json

import pytest

from ases import tokens
from ases.bench.schema import Task, read_tasks, write_jsonl
from ases.index.partition import Region
from scripts import desktop_v6_select as pick


def _audit(name, files):
    return Task(name, "T6", 2002, 900000, "private prompt", "readonly", k=len(files),
                meta={"patch": [dict(file=f"part{i}.py", old="return 11", new="return 22") for i in files],
                      "violations": [f"part{i}.value" for i in files]})


def _guard(name, files):
    return Task(name, "T2", 2002, 900000, "private prompt", "readonly", k=len(files), answer=1,
                meta={"chain": {"entry": "part0.value", "files": [f"part{i}.py" for i in files],
                                "steps": [f"part{i}.value" for i in files]}})


@pytest.fixture
def suite(tmp_path, monkeypatch):
    repo = tmp_path / "original"
    repo.mkdir()
    for i in range(10):
        (repo / f"part{i}.py").write_text("def value():\n    return 11\n", encoding="utf-8")
    monkeypatch.setattr(pick.config, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(pick.synth, "_clean_repo", lambda *args: repo)
    actual_index = pick.build_index
    parts = [Region("a", [f"part{i}.py" for i in range(6)], 100)]
    parts.extend(Region(str(i), [f"part{i}.py"], 30) for i in range(6, 10))

    def build(path, **kwargs):
        assert kwargs["window"] == 200000 and kwargs["profile"] == "knowledge" and kwargs["llm"] is None
        idx = actual_index(path, **kwargs)
        idx.regions = parts
        return idx

    monkeypatch.setattr(pick, "build_index", build)
    return tmp_path / "bench/data/s0-900k/dev.jsonl", tmp_path / "out", parts


def test_probe_finds_first_maximal_spread_and_freezes_one_row(suite):
    path, out, _ = suite
    tasks = [_audit("a", [1, 2, 3, 4, 6]), _audit("b", [1, 6, 7, 8, 9]), _audit("c", [2, 6, 7, 8, 9])]
    write_jsonl(path, reversed(tasks))
    plan = pick.select("probe", out)
    target = out / "tasks.jsonl"
    assert read_tasks(target) == [tasks[1]]
    assert plan == dict(stage="probe", seed=2002, task_id="b", kind="T6",
                        tasks_sha256=sha256(target.read_bytes()).hexdigest(),
                        regions=5, evidence_regions=5, evidence_items=5, max_region_items=1,
                        primary_estimate=tokens.estimate("    return 22\n" * 5), unique_source_estimate=220)
    assert "part" not in json.dumps(plan) and "private" not in json.dumps(plan)
    assert pick.select("probe", out) == plan
    write_jsonl(path, tasks[:1])
    with pytest.raises(ValueError, match="tasks_drift"):
        pick.select("probe", out)
    assert read_tasks(target) == [tasks[1]]


def test_guard_requires_single_region_and_no_patch(suite):
    path, out, _ = suite
    write_jsonl(path, [_guard("a", [2, 6]), _guard("b", [1, 3])])
    plan = pick.select("guard", out)
    assert plan["task_id"] == "b" and plan["evidence_regions"] == 1 and plan["evidence_items"] == 3


def test_replica_is_from_fresh_deterministic_development_seed(tmp_path, monkeypatch):
    monkeypatch.setattr(pick, "_TARGET", 150000)
    monkeypatch.setattr(pick.config, "REPO_ROOT", tmp_path)
    first = pick._candidates("replicate", tmp_path / "one")
    assert len(first) == 4 and all(t.repo_seed == 60022002 and t.type == "T6" and t.k == 5 for t in first)
    assert first == pick._candidates("replicate", tmp_path / "two")


@pytest.mark.parametrize("failure", ["no_candidates", "same_region", "too_many_regions", "missing_primary",
                                     "unmapped", "overlap", "missing_patch", "bad_stage"])
def test_no_publication_on_ineligible_or_unverifiable_task(suite, failure):
    path, out, parts = suite
    task = _audit("a", [1, 2, 3, 4, 6])
    if failure == "same_region":
        task = _audit("a", [1, 2, 3, 4, 5])
    elif failure == "too_many_regions":
        parts.extend(Region(str(i), [], 0) for i in range(10, 18))
    elif failure == "unmapped":
        parts[1].files.clear()
    elif failure == "overlap":
        parts[1].files.append("part1.py")
    elif failure == "missing_primary":
        task.meta["violations"][0] = "part5.value"
    elif failure == "missing_patch":
        task.meta["patch"].pop()
    write_jsonl(path, [] if failure == "no_candidates" else [task])
    with pytest.raises(ValueError):
        pick.select("invalid" if failure == "bad_stage" else "probe", out)
    assert not (out / "tasks.jsonl").exists()
