"""Exercise the CLI, portal queue and wire payloads with the in-memory platform."""

import hashlib
import json
import re
from datetime import datetime

import pytest

from ases import abilities, agent_package, cli, config, eval_bundle, eval_dispatch, eval_holdout as policy
from ases.eval_experiments import catalog, preview
from ases.eval_metrics import matching_attempts
from ases.eval_platform import EvalPlatform, EvalPlatformError
from ases.eval_tasks import EvalTasks

from test_eval_program import PlatformStub, _settle


@pytest.fixture
def stub(monkeypatch, tmp_path):
    platform = PlatformStub(faults="")
    monkeypatch.setattr(config, "RUNS_DIR", tmp_path)
    monkeypatch.setattr(EvalPlatform, "from_env", lambda _: platform.client)
    return platform


def spec(stub, suite):
    version = stub.mock.versions[0]
    return {"eval_set": suite, "version": version["label"], "agent_engine": version["engine"], "model": "demo"}


def command(stub, suite):
    return ["eval", "submit", "--suite", suite, "--engine", "opencode", "--model", "demo",
            "--version", spec(stub, suite)["version"]]


def test_classification():
    assert policy.TIERS == {
        "swe-bench-pro-21": "diagnostic", "perf-acceptance": "diagnostic",
        "swe-bench-pro-v2-python": "split", "swe-bench-pro-v2-python#diag": "diagnostic",
        "swe-bench-pro-v2-python#holdout": "holdout", "swe-bench-verified": "holdout",
        "multi-swe-bench-java": "holdout", "deepswe": "holdout", "swe-bench-pro-v2-go-js": "holdout",
        "vibench-v1": "excluded", "zero2repo": "excluded",
    }
    assert policy.classify("new-suite") == policy.classify("deepswe#diag") == "excluded"


def test_split_registration_and_drift(tmp_path, stub, capsys):
    assert policy.SALT == "ases-pro-v2-python-v1/"
    command = ["eval", "split", "--suite", policy.PRO_V2]
    rows = stub.mock.tasks[policy.PRO_V2]
    assert cli.main(command) == 0
    file = tmp_path / "eval-holdout/pro-v2-split.json"
    original = file.read_bytes()
    groups = json.loads(original)
    ids = {row["short_id"] for row in rows}
    diag = {i for i in ids if hashlib.sha256(("ases-pro-v2-python-v1/" + i).encode()).digest()[0] % 2 == 0}
    assert groups == {"diag": sorted(diag), "holdout": sorted(ids - diag)}
    assert json.loads(capsys.readouterr().out) == {policy.DIAG: len(diag), policy.HOLDOUT: len(ids - diag)}
    rows.reverse()
    assert cli.main(command) == 0 and file.read_bytes() == original
    fresh = tmp_path / "another"
    config.RUNS_DIR = fresh
    assert cli.main(command) == 0 and (fresh / "eval-holdout" / file.name).read_bytes() == original
    config.RUNS_DIR = tmp_path
    rows[0] = {"short_id": "replacement"}
    with pytest.raises(SystemExit):
        cli.main(command)
    assert "新增 1 题，移除 1 题" in capsys.readouterr().err
    with pytest.raises(EvalPlatformError, match="变化"):
        stub.client.submit(spec(stub, policy.DIAG))
    assert file.read_bytes() == original and not stub.run_payloads


def test_round_sender_rejects_unauthorized_or_unfrozen_submissions(stub):
    client = stub.client
    assert not hasattr(client, "post_authorized")
    with pytest.raises(EvalPlatformError, match="授权"):
        client._post_authorized_round(spec(stub, "swe-bench-verified"))
    halves = eval_dispatch.split(client, register=True)
    for slug, other in ((policy.DIAG, "holdout"), (policy.HOLDOUT, "diag")):
        for extra in ({}, {"tasks": []}, {"tasks": halves[other][:1]}):
            with pytest.raises(EvalPlatformError, match="冻结"):
                client._post_authorized_round({**spec(stub, slug), **extra}, authorized_suite=slug)
    assert not stub.run_payloads


def test_halves_enforce_membership_and_use_real_suite_on_wire(tmp_path, stub):
    client = stub.client
    for slug in (policy.PRO_V2, policy.DIAG):
        with pytest.raises(EvalPlatformError, match="eval split"):
            client.submit(spec(stub, slug))
    halves = eval_dispatch.split(client, register=True)
    for slug in (policy.PRO_V2, policy.HOLDOUT):
        with pytest.raises(EvalPlatformError):
            client.submit(spec(stub, slug))
    with pytest.raises(EvalPlatformError, match="不属于"):
        client.submit({**spec(stub, policy.DIAG), "tasks": halves["holdout"][:1]})
    assert not stub.run_payloads
    store = EvalTasks(tmp_path / "db", client)
    for slug, key in ((policy.DIAG, "diag"), (policy.HOLDOUT, "holdout")):
        data = spec(stub, slug)
        if key == "holdout":
            data["holdout"] = {"checked": True, "slug": slug, "reason": "最终验收"}
        ident = store.submit(data)
        assert store.submit(data, request_id=ident) == ident
        assert store.get(ident)["spec"]["eval_set"] == slug
        assert store.sync_once()
        payload = stub.run_payloads[-1]
        assert payload["eval_set"] == policy.PRO_V2 and payload["tasks"] == halves[key]
        assert "holdout" not in payload
        _settle(store)
    assert eval_dispatch.last_dispatch(policy.HOLDOUT)["reason"] == "最终验收"
    plan = preview(client, {"key": "formal", "suite": policy.HOLDOUT, "model": "gateway-demo-model"})
    assert not plan["blocked"] and plan["attempts"] == 6 * len(halves["holdout"])
    task = plan["tasks"][0]
    row = {"rep": 1, "run": {"eval_set": policy.PRO_V2}, "attempts": [{"short_id": task}]}
    assert (task, 1) in matching_attempts(plan, {"rounds": [row]})


def test_cli_gate_repeat_and_shared_portal_history(stub, tmp_path, capsys):
    slug = "deepswe"
    cmd = command(stub, slug)
    for args in ([], ["--allow-excluded"], ["--unlock-holdout", policy.PRIMARY, "--reason", "验收"],
                 ["--unlock-holdout", slug, "--reason", "  "]):
        with pytest.raises(SystemExit):
            cli.main(cmd + args)
    with pytest.raises(SystemExit):
        cli.main(["eval", "run-ases", "--suite", slug, "--model", "demo"])
    assert not stub.calls
    args = cmd + ["--unlock-holdout", slug, "--reason", "冻结后验收"]
    assert cli.main(args) == 0
    history = tmp_path / "eval-holdout/dispatched.json"
    first, = json.loads(history.read_bytes())
    assert first["suite"] == slug and first["reason"] == "冻结后验收"
    assert re.fullmatch("[a-f0-9]{40,64}", first["commit"]) and datetime.fromisoformat(first["time"]).tzinfo
    assert not set(first) & stub.run_payloads[0].keys()
    assert cli.main(["eval", "runs", "--suite", slug]) == 0
    with pytest.raises(SystemExit):
        cli.main(args)
    message = capsys.readouterr().err
    assert all(value in message for value in first.values())
    assert len(stub.run_payloads) == 1
    row = next(row for row in catalog(stub.client)["suites"] if row["slug"] == slug)
    assert row["previous"] == first
    assert cli.main(args + ["--confirm-previous", first["id"]]) == 0
    with pytest.raises(SystemExit):
        cli.main(args + ["--confirm-previous", first["id"]])
    assert len(json.loads(history.read_bytes())) == len(stub.run_payloads) == 2


@pytest.mark.parametrize("field", ["token=", "PASSWORD = ", "Bearer ", "bearer ", "api_key: ", "密钥client_secret=",
                                  '"password":', "Cookie: ", "Authorization: Basic "])
def test_credentials_are_rejected_before_audit_or_echo(field, stub, tmp_path, capsys):
    slug = "deepswe"
    reason = "验收 " + field + "placeholder"
    with pytest.raises(SystemExit):
        cli.main(command(stub, slug) + ["--unlock-holdout", slug, "--reason", reason])
    message = capsys.readouterr().err
    assert "凭据" in message and "placeholder" not in message
    with pytest.raises(EvalPlatformError, match="凭据"):
        eval_dispatch.Unlock(slug, reason).record()
    assert not stub.run_payloads and not (tmp_path / "eval-holdout/dispatched.json").exists()


def test_old_unsafe_reason_is_hidden_in_both_confirmation_views(stub, tmp_path, capsys):
    slug = "deepswe"
    eval_dispatch.Unlock(slug, "验收").record()
    path = tmp_path / "eval-holdout/dispatched.json"
    entry, = json.loads(path.read_bytes())
    old = json.dumps([{**entry, "reason": "token=placeholder"}])
    path.write_text(old)
    with pytest.raises(SystemExit):
        cli.main(command(stub, slug) + ["--unlock-holdout", slug, "--reason", "复核"])
    previous = next(s["previous"] for s in catalog(stub.client)["suites"] if s["slug"] == slug)
    for view in (capsys.readouterr().err, str(previous)):
        assert "placeholder" not in view and "已隐藏" in view and entry["id"] in view
    assert path.read_text() == old and not stub.run_payloads


def test_portal_confirmation_and_one_audit_per_job(stub, tmp_path):
    slug = "swe-bench-verified"
    tasks = EvalTasks(tmp_path / "db", stub.client)
    data = {**spec(stub, slug), "repeats": [1, 2]}
    unlock = {"checked": True, "slug": slug, "reason": "独立验收"}
    for invalid in (None, {**unlock, "slug": policy.HOLDOUT}, {**unlock, "checked": False},
                    {**unlock, "reason": ""}, {**unlock, "checked": 1}):
        with pytest.raises(EvalPlatformError):
            tasks.submit({**data, "holdout": invalid})
    assert not tasks.history()
    submission = {**data, "holdout": unlock}
    job = tasks.submit(submission)
    assert tasks.submit(submission, request_id=job) == job
    with pytest.raises(EvalPlatformError, match="上次下发"):
        tasks.submit(submission)
    first = eval_dispatch.last_dispatch(slug)
    assert job == tasks.history()[0]["id"] and "holdout" not in tasks.get(job)["spec"]
    assert len(json.loads((tmp_path / "eval-holdout/dispatched.json").read_bytes())) == 1
    tasks.submit({**data, "holdout": {**unlock, "confirm_previous": first["id"]}})
    assert len(tasks.history()) == 2


def test_corrupt_registration_and_dispatch_history_fail_closed(stub, tmp_path):
    folder = tmp_path / "eval-holdout"
    folder.mkdir()
    split = folder / "pro-v2-split.json"
    split.write_bytes(b"{}")
    with pytest.raises(EvalPlatformError, match="人工核对"):
        eval_dispatch.split(stub.client, register=True)
    assert split.read_bytes() == b"{}"
    slug = "deepswe"
    log = folder / "dispatched.json"
    log.write_bytes(b"[")
    with pytest.raises(EvalPlatformError, match="dispatched.json"):
        stub.client.submit({**spec(stub, slug), "holdout": {"checked": True, "slug": slug, "reason": "验收"}})
    assert log.read_bytes() == b"[" and not stub.run_payloads
    assert stub.client.runs(suite=slug)


@pytest.mark.parametrize("slug", ["zero2repo", "vibench-v1"])
def test_exclusion_and_cli_override(stub, slug, capsys):
    with pytest.raises(SystemExit):
        cli.main(command(stub, slug))
    assert policy.EXCLUDED_REASON in capsys.readouterr().err and not stub.run_payloads
    assert cli.main(command(stub, slug) + ["--allow-excluded"]) == 0
    assert stub.run_payloads[0]["eval_set"] == slug
    with pytest.raises(EvalPlatformError, match="尚未分级"):
        stub.client.submit(spec(stub, "unknown"))


def test_default_recipes_and_knockout_packages(tmp_path, stub, monkeypatch):
    client = stub.client
    expected = {"quick": 1, "smoke": 2, "pilot": 18, "ablation": 108, "ablation-knockout": 108,
                "focus": 72, "repeat": 180, "formal": 3000, "paired5": 10, "paired": 40}
    for row in catalog(client)["recipes"]:
        key = row["key"]
        suite = policy.DEMO if key in ("quick", "smoke") else "swe-bench-verified" if key == "formal" else policy.PRIMARY
        plan = preview(client, {"key": key, "model": "gateway-demo-model"})
        assert plan["eval_set"] == row["suite"] == suite
        assert plan["tier"] == row["tier"] == policy.classify(suite)
        assert plan["attempts"] == row["attempts"] == expected.pop(key) and not plan["blocked"]
    assert not expected
    selection = {"key": "ablation-knockout", "model": "gateway-demo-model"}
    plan = preview(client, selection)
    full, *arms = plan["arms"]
    assert full["abilities"] == list(abilities.ALL) and len(arms) == 8
    assert {arm["knockout"] for arm in arms} == set(abilities.ALL)
    effective = {"map": ["board", "verify"], "knowledge": ["map", "experts", "board", "verify", "consult"],
                 "experts": ["map", "knowledge", "overview", "board", "verify"],
                 "board": ["map", "knowledge", "experts", "overview"]}
    labels = {item["id"]: item["title"] for item in catalog(client)["focus"]}
    for i, (arm, pair) in enumerate(zip(arms, plan["comparisons"], strict=True), 1):
        assert pair["left"] == 0 and pair["right"] == i and pair["ability"] == arm["knockout"]
        single = [item for item in abilities.ALL if item != arm["knockout"]]
        assert arm["abilities"] == effective.get(arm["knockout"], single)
        assert list(abilities.validate(arm["abilities"])) == arm["abilities"]
        assert set(pair["disabled"]) == set(abilities.ALL) - set(arm["abilities"])
        assert arm["name"] == "关闭" + pair["name"] == "关闭" + "、".join(labels[k] for k in pair["disabled"])
        if arm["knockout"] in effective:
            with pytest.raises(ValueError, match="需要"):
                abilities.validate(single, knockout=arm["knockout"])
    # Exercise actual package serialization and the mock's decoding, without the large runtime.
    runtime = tmp_path / "runtime"
    runtime.write_bytes(b"fixture")
    build = agent_package.build
    sources = tmp_path / "ases"
    sources.mkdir()
    monkeypatch.setattr(eval_bundle, "bundle_opencode", lambda archive: None)
    monkeypatch.setattr(agent_package, "build", lambda directory, **opts: build(
        directory, runtime=runtime, runtime_sha256=hashlib.sha256(runtime.read_bytes()).hexdigest(),
        sources=sources, **opts))
    tasks = EvalTasks(tmp_path / "db", client)
    job = tasks.submit({"experiment": selection, "digest": plan["digest"]})
    _settle(tasks, limit=100)
    result = tasks.get(job)
    assert result["experiment"] == plan
    assert [a["abilities"] for a in result["arms"]] == [a["abilities"] for a in plan["arms"]]
    assert [c["disabled"] for c in result["experiment_metrics"]["comparisons"]] == [
        c["disabled"] for c in plan["comparisons"]]
    assert list(stub.mock.version_abilities.values()) == [tuple(arm["abilities"]) for arm in plan["arms"]]
    assert len(stub.run_payloads) == 9
