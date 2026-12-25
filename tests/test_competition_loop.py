import argparse
import json
from pathlib import Path

import pytest

from scripts import competition_loop as loop


def test_checked_in_plan_is_effective_and_dry_by_default(monkeypatch):
    plan = json.loads(loop.PLAN.read_bytes())
    ids, choices = loop.validate(plan, 3)
    assert len(ids) == len(set(ids)) == 3
    assert len(choices) >= 2 and (loop.ROOT / "tests" / plan["test"]).is_file()
    monkeypatch.setattr(loop, "_invoke", lambda *_: pytest.fail("unexpected launch"))
    assert loop.main([]) == 0
    with pytest.raises(ValueError):
        loop.main(["run"])
    with pytest.raises(ValueError):
        loop.validate(dict(plan, arms=plan["arms"][:1]), 2)


def test_cycle_stops_on_first_error_and_protects_existing_plan(tmp_path, monkeypatch):
    plan = json.loads(loop.PLAN.read_bytes())
    ids, choices = loop.validate(plan, 3)
    source = Path("bench/data") / plan["source"]
    (tmp_path / source).parent.mkdir(parents=True)
    (tmp_path / source).write_bytes(b"fixture")
    monkeypatch.setattr(loop, "ROOT", tmp_path)
    monkeypatch.setattr(loop, "_profile", lambda _: "b" * 64)
    monkeypatch.setattr(loop, "_git", lambda *a: "" if a[0] == "status" else "a" * 40)
    calls = []
    monkeypatch.setattr(loop, "_invoke", lambda *a: calls.append(a) or 1)
    args = argparse.Namespace(cycle=1, budget_per_arm=1, profile="local")
    assert loop.cycle(plan, ids, choices, args) == 1 and len(calls) == 1
    args.budget_per_arm = 2
    with pytest.raises(ValueError, match="configuration changed"):
        loop.cycle(plan, ids, choices, args)
    assert len(calls) == 1


def test_scripted_cycle_and_invalid_metering(tmp_path, monkeypatch):
    from ases.bench.schema import RunResult, write_jsonl

    plan = json.loads(loop.PLAN.read_bytes())
    ids, choices = loop.validate(plan, 1)
    source = Path("bench/data") / plan["source"]
    (tmp_path / source).parent.mkdir(parents=True)
    (tmp_path / source).write_bytes(b"fixture")
    monkeypatch.setattr(loop, "ROOT", tmp_path)
    monkeypatch.setattr(loop, "_profile", lambda _: "b" * 64)
    monkeypatch.setattr(loop, "_git", lambda *a: "" if a[0] == "status" else "a" * 40)
    arms = []
    rejected = 0

    def invoke(module, command, *args):
        assert module == "ases"
        if command == "run":
            out = Path(args[args.index("--exp") + 1])
            arms.append(out.name)
            assert args[args.index("--only-ids") + 1] == ids[0]
            assert args[args.index("--tech") + 1].endswith("=" + out.name)
            write_jsonl(out / "results.jsonl", [
                RunResult(ids[0], "C", f"C-{ids[0]}-r0", False, rejected_calls=rejected,
                          meta={"git_commit": "a" * 40, "max_delivered_tokens": 100, "unmetered_calls": 0,
                                "techniques": {plan["variable"]: out.name}})])
        return 0

    monkeypatch.setattr(loop, "_invoke", invoke)
    args = argparse.Namespace(cycle=1, budget_per_arm=1, profile="local")
    assert loop.cycle(plan, ids, choices, args) == 0 and arms == plan["arms"]
    args.cycle, rejected = 2, 1
    with pytest.raises(ValueError, match="invalid arm"):
        loop.cycle(plan, ids, choices, args)
    assert arms == plan["arms"] + [plan["arms"][0]]

def test_pricing_guard_and_configuration_fingerprint(tmp_path, monkeypatch):
    models = tmp_path / "models.json"
    monkeypatch.setenv("ASES_MODELS_FILE", str(models))
    profile = {"base_url": "https://fixture.invalid/v1", "model": "fixture", "context_window": 200000}

    def apply(**overrides):
        models.write_text(json.dumps({"profiles": {"example": profile | overrides}}))
        return loop._profile("example")

    with pytest.raises(ValueError, match="no pricing"):
        apply()
    with pytest.raises(ValueError, match="window"):
        apply(free=True, context_window=199999)
    assert apply(free=True) != apply(price_input=3)
    assert apply(price_input=3) != apply(price_input=4)
