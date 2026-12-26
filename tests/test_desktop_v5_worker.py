"""Exercise the isolated worker contract using temporary checkout stand-ins."""

import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

WORKER = Path(__file__).resolve().parents[1] / "scripts/desktop_v5_worker.py"
PLANS = """
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
PLAN = ROOT / "branch.json"
ARMS = {"02-partition": ("shop", "split", ["static", "random", "directory"])}
EXPERIMENTS = {"02-partition": ("T6", "index=code")}
def validate(plan, limit):
    return ["p","q","r","s"][:limit], ["index=code,split="+k for k in plan["arms"]]
def _git(*args):
    assert args == ("rev-parse", "HEAD")
    return "a"*40
def _profile(profile):
    assert profile == "local"
    return "b"*64
def cycle(plan, ids, choices, args):
    assert ids == ["q","s"] and choices[-1] == "index=code,split=directory"
    assert (args.profile, args.cycle, args.budget_per_arm) == ("local", 3, 2.5)
    print("raw cycle output")
    return _invoke("stubcli")
"""
AUDITOR = """
import json
from types import SimpleNamespace as Record
SUITES = {"shop": "bench.txt"}
def _settings(folder):
    return json.loads((folder / "exp.json").read_bytes())
def _plan(cfg, suite):
    return [Record(id=k) for k in cfg["ids"]]
def _read(folder, cfg, pairs):
    rows = {key: Record(task_id=i, success=i!=cfg["failed"]) for key,i in pairs.items()}
    counts = {key: dict(tokens=3, calls=1, expert_calls=int(i=="s"), seconds=1, usd=0)
              for key,i in pairs.items()}
    return rows, counts, 1, 0
def exposure(variable, rows, old, counts):
    assert variable == "split" and len(rows) == 1
    key = next(iter(rows))
    return {"active": counts[key]["expert_calls"]}
def audit(base, folder, suite, variable):
    assert base.name == "static" and (suite,variable) == ("shop","split")
    if _settings(folder)["invalid"]:
        raise ValueError("raw error in results")
    return {"name": folder.name, "exposure":{"candidate":{"active":1}}}
"""


def call(tree, request, error=None):
    r = subprocess.run([sys.executable, "-I", str(WORKER)], cwd=tree,
                       input=json.dumps(request).encode(), capture_output=True)
    assert not r.stderr and b"raw" not in r.stdout and r.returncode == (2 if error else 0)
    data = json.loads(r.stdout)
    if error:
        assert data == {"error": error}
    return data


@pytest.fixture
def tree(tmp_path):
    def write(name, data):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")
    write("scripts/competition_loop.py", PLANS)
    write("src/stubcli.py", "import sys; print('raw child output'); print('raw error', file=sys.stderr)")
    write("src/ases/__init__.py", "")
    write("src/ases/bench/__init__.py", "")
    write("src/ases/bench/loop_audit.py", AUDITOR)
    write("src/ases/bench/schema.py", """
from types import SimpleNamespace
def read_tasks(path):
    return [SimpleNamespace(id=i, type="T6" if i!="x" else "T7") for i in path.read_text()]
""")
    write("bench/data/bench.txt", "pxqrs")
    write("branch.json", dict(direction="02-partition", suite="shop", variable="split",
                             arms=["static", "random", "directory"], source="bench.txt"))
    return tmp_path


def selection(tree):
    plan = call(tree, {"op": "plan", "profile": "local"})
    assert plan["ids"] == list("pqrs") and plan["configuration"] == "b" * 64
    return dict(plan, op="run", profile="local", commit="a"*40, cycle=3, ids=["q", "s"], budget=2.5)


def test_explicit_run_only_with_bound_subset_and_quiet_child(tree):
    registry = call(tree, {"op": "registry", "direction": "02-partition"})
    assert "configuration" not in registry and registry == call(tree, {"op": "plan"})
    call(tree, {"op": "registry", "direction": "other"}, "unknown_direction")
    req = selection(tree)
    assert call(tree, req) == {"ok": True}
    for ids in ([], ["q", "q"], ["s", "q"], ["x"]):
        call(tree, dict(req, ids=ids), "bad_ids")
    call(tree, dict(req, commit="c"*40), "identity_drift")
    call(tree, dict(req, configuration="c"*64), "plan_drift")
    call(tree, dict(req, budget=0), "bad_budget")
    call(tree, dict(req, op="retry"), "bad_operation")


def test_audit_registered_nonprefix_selection_and_per_id_exposure(tree):
    req = selection(tree)
    folder = tree / "runs/competition" / req["direction"] / req["commit"] / "round-3"
    manifest = {k: v for k, v in req.items() if k not in ("op", "cycle")}
    manifest.update(choices=["index=code,split="+a for a in req["arms"]],
                    profile=hashlib.sha256(b"local").hexdigest())
    for name, failed in zip(req["arms"], ["s", None, "q"], strict=True):
        (folder / name).mkdir(parents=True)
        cfg = dict(git_commit=req["commit"], ids=req["ids"], budget=2.5, model_profile="local", reps=1,
                   concurrency=1, small_window=200000, big_window=1000000, failed=failed, invalid=False,
                   techniques={"index": "code", "split": name})
        path = folder / name / "exp.json"
        path.write_text(json.dumps(cfg))
    (folder / "plan.json").write_text(json.dumps(manifest))
    req.update(op="audit", folder=str(folder))
    result = call(tree, req)
    assert result["baseline"] == "static" and result["failed_ids"] == ["q", "s"]
    assert list(result["comparisons"]) == ["random", "directory"]
    assert all(c["active_ids"] == ["s"] for c in result["comparisons"].values())
    assert all([d["tokens"] for d in c["task_deltas"]] == [0, 0] for c in result["comparisons"].values())
    for change, code in (({"configuration": "d"*64}, "manifest_drift"), ({"cycle": 2}, "wrong_round"),
                         ({"ids": ["x"]}, "bad_ids"), ({"tasks": "c"*64}, "suite_drift")):
        call(tree, dict(req, **change), code)
    for change, code in (({"budget": 3}, "settings_drift"), ({"invalid": True}, "audit_failed"),
                         ({"techniques": {"split": "directory", "index": "auto"}}, "switch_drift")):
        path.write_text(json.dumps(dict(cfg, **change)))
        call(tree, req, code)
