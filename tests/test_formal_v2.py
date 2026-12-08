import json
import subprocess
from collections import Counter
from contextlib import nullcontext
from dataclasses import replace
from hashlib import sha256
from threading import Lock
from types import SimpleNamespace

import pytest

from ases import cli, config
from ases.agents.kernels import KERNELS, KernelSelection
from ases.agents.pi import AgentResult
from ases.bench import cli_run, formal_v2
from ases.bench._patches import apply_patches
from ases.bench.formal import _Gate, _Unit
from ases.bench.formal_v2_report import _comparison_rows, _headline, build_formal_report
from ases.bench.schema import RunResult, read_results, write_jsonl
from ases.gateway.chat import estimate_prompt
from ases.gateway.client import FakeClient, LLMError
from ases.ledger import Ledger

PROFILE = "company-alias"
MODEL_ID = "company-model/v42"
SEEDS = (9183781, 2841228, 7764456)
SMALL, BIG = 8_000, 24_000


def _commit(checkout, *paths):
    subprocess.run(["git", "add", "--", *paths], cwd=checkout, check=True)
    subprocess.run(["git", "-c", "user.name=Formal Test", "-c", "user.email=formal@example.invalid",
                    "commit", "-qm", "fixture"], cwd=checkout, check=True)


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    checkout = tmp_path / "checkout"
    source = checkout / "src" / "fixture.py"
    source.parent.mkdir(parents=True)
    source.write_text("VALUE = 1\n", encoding="utf-8", newline="\n")
    subprocess.run(["git", "init", "-q", str(checkout)], check=True)
    _commit(checkout, "src")
    monkeypatch.setattr(config, "REPO_ROOT", checkout)
    models = tmp_path / "models.json"
    profile = {"base_url": "https://endpoint.example.invalid/private-route", "model": MODEL_ID,
               "context_window": 1_000_000, "max_output": 256, "free": True,
               "label": "Private model label", "extra_headers": {"X-Mode": "fixture-header"}}

    def save_profile(*, name=PROFILE, **changes):
        models.write_text(json.dumps({"profiles": {name: profile | changes}}), encoding="utf-8", newline="\n")

    save_profile()
    monkeypatch.setenv("ASES_MODELS_FILE", str(models))
    monkeypatch.delenv("ASES_MODEL_PROFILE", raising=False)
    monkeypatch.delenv("ASES_KERNEL", raising=False)
    versions = {"pi": "1.5.2"}
    monkeypatch.setitem(KERNELS, "pi", lambda: KernelSelection("pi", versions["pi"]))
    return SimpleNamespace(checkout=checkout, source=source, versions=versions, save_profile=save_profile)


def _freeze(root, monkeypatch, *options, default_windows=False):
    # Repeat one draw to verify de-duplication without sorting the registered seeds.
    draws = iter((SEEDS[0], *SEEDS))
    monkeypatch.setattr(formal_v2.secrets, "randbits", lambda bits: next(draws))
    windows = [] if default_windows else ["--small", str(SMALL), "--big", str(BIG)]
    assert cli.main(["formal", "init", "--model-profile", PROFILE, "--out", str(root),
                     "--isolation", "none", *windows, *options]) == 0
    return formal_v2.load_frozen(root)


def _command(name, root, *options):
    return cli.main(["formal", name, str(root), *options])


def test_freeze_default_mix_explicit_techniques_public_fields_and_pilot(tmp_path, runtime, monkeypatch, capsys):
    pilot = tmp_path / "pilot"
    write_jsonl(pilot / "results.jsonl", [
        RunResult("pilot", group, f"{group}-pilot-r{rep}", True, n_calls=calls,
                  secs=(60, 180)[rep])
        for group, calls in {"C": 3, "B": 5, "B0": 1, "C1": 2}.items() for rep in range(2)
    ])
    ablation = tmp_path / "ablation.md"
    ablation.write_text("Baseline experiment\n", encoding="utf-8", newline="\n")
    root = tmp_path / "formal"
    frozen = _freeze(root, monkeypatch, "--pilot", str(pilot), "--ablation-report", str(ablation),
                     "--tech", "index=knowledge,protocol=v2,consult=on,sweep=on,verify=off", default_windows=True)
    out = capsys.readouterr()
    assert "1,104 runs, approximately 3,216 model calls and 36.8 serial hours" in out.out
    assert "Pilot medians applied to 1,104/1,104" in out.out and "ablation report" not in out.err
    raw = (root / "protocol.json").read_text(encoding="utf-8")
    data = json.loads(raw)
    assert data["schema_version"] == 2 and data["seeds"] == list(SEEDS) and data["reps"] == 2
    assert (data["small_window"], data["big_window"], data["repo_tokens"]) == (200_000, 1_000_000, 900_000)
    assert data["model_id_sha256"] == sha256(MODEL_ID.encode()).hexdigest()
    assert data["context_window"] == 1_000_000 and data["kernel"] == {"name": "pi", "version": "1.5.2"}
    assert data["ablation_report_sha256"] == sha256(ablation.read_bytes()).hexdigest()
    assert all(private not in raw for private in (MODEL_ID, PROFILE, "endpoint.example.invalid", "private-route",
                                                 "Private model label", "fixture-header", str(ablation), str(pilot)))
    assert all("auto" not in values.values() for values in data["techniques"].values())
    assert data["techniques"]["C/T7"] == {"index": "knowledge", "protocol": "v2", "consult": "on", "sweep": "on",
                                          "verify": "off", "global_view": "on", "split": "static",
                                          "recursive": "off", "resolve": "off"}
    assert all(values["recursive"] == values["resolve"] == "off" for values in data["techniques"].values())
    assert data["techniques"]["C1/T7"]["consult"] == "off" and data["techniques"]["C1/T7"]["sweep"] == "off"
    assert data["techniques"]["C/T1"]["sweep"] == "off" and "C1/T1" not in data["techniques"]
    for seed in SEEDS:
        path, tasks = frozen.read_seed(seed)
        assert Counter(task.type for task in tasks) == {
            "T2": 12, "T6": 12, "T7": 8, "T8": 8, "T1": 4, "T3": 4, "T4": 4,
        }
        assert {task.repo_tokens for task in tasks} == {900_000}
        assert sha256(path.read_bytes()).hexdigest() == data["task_sha256"][str(seed)]
    saved = tmp_path / "repeat.jsonl"
    write_jsonl(saved, formal_v2.seed_tasks(SEEDS[0], 900_000, tmp_path / "generation"))
    assert saved.read_bytes() == frozen.read_seed(SEEDS[0])[0].read_bytes()


def test_check_and_run_refuse_mutations_before_starting_gateway(tmp_path, runtime, monkeypatch, capsys):
    root = tmp_path / "formal"
    runtime.save_profile(max_output=None)
    frozen = _freeze(root, monkeypatch)
    assert frozen.settings.repo_tokens < BIG * 9 // 10
    assert "no ablation report referenced" in capsys.readouterr().err

    def no_gateway(*args, **kwargs):
        pytest.fail("dry-run or failed verification started a gateway")

    monkeypatch.setattr(cli_run, "make_server", no_gateway)
    assert _command("check", root) == 0
    assert _command("report", root) == 0
    assert (root / "report.md").read_text(encoding="utf-8").startswith("未决定，因为")
    with pytest.raises(SystemExit, match="2"):
        cli.main(["formal", "init", "--model-profile", PROFILE, "--out", str(root), "--isolation", "none"])
    assert "A formal protocol already exists" in capsys.readouterr().err

    def refuses(action, message, *options):
        with pytest.raises(SystemExit, match="2"):
            _command(action, root, *options)
        assert message in capsys.readouterr().err

    path, _ = frozen.read_seed(SEEDS[-1])
    original = path.read_bytes()
    path.write_bytes(original + b"\n")
    for action in ("check", "run", "report"):
        refuses(action, f"Seed {SEEDS[-1]} task SHA-256 mismatch")
    path.write_bytes(original)
    runtime.save_profile(model="other-model")
    refuses("check", "Model ID SHA-256 mismatch")
    refuses("run", "Model ID SHA-256 mismatch", "--model-profile", PROFILE)
    runtime.save_profile(context_window=900_000)
    refuses("check", "Model context window differs")
    runtime.save_profile(name="elsewhere", base_url="https://other.example.invalid/v1")
    assert _command("check", root) == 0
    runtime.versions["pi"] = "1.5.3"
    refuses("run", "Kernel version differs")
    runtime.versions["pi"] = "1.5.2"

    protocol_path = root / "protocol.json"
    original = protocol_path.read_bytes()
    data = json.loads(original) | {"accept_estimated": True}
    protocol_path.write_text(json.dumps(data), encoding="utf-8", newline="\n")
    refuses("report", "Frozen protocol SHA-256 mismatch")

    digest_path = root / "protocol.sha256"
    for name in ("recursive", "resolve"):
        for value in (None, "auto"):
            data = json.loads(original)
            switches = data["techniques"]["C/T7"]
            if value is None:
                del switches[name]
            else:
                switches[name] = value
            raw = json.dumps(data).encode("utf-8")
            protocol_path.write_bytes(raw)
            digest_path.write_text(sha256(raw).hexdigest() + "\n", encoding="ascii", newline="\n")
            refuses("check", "All formal techniques must be resolved")
    protocol_path.write_bytes(original)
    digest_path.write_text(sha256(original).hexdigest() + "\n", encoding="ascii", newline="\n")
    (runtime.checkout / "notes.md").write_text("New docs-only commit\n", encoding="utf-8", newline="\n")
    _commit(runtime.checkout, "notes.md")
    assert _command("check", root) == 0
    runtime.source.write_text("VALUE = 2\n", encoding="utf-8", newline="\n")
    refuses("check", "src/ has uncommitted changes")
    _commit(runtime.checkout, "src")
    refuses("run", "src/ tree differs from the frozen source tree")


def test_fake_formal_runs_all_families_and_retries_only_infra(tmp_path, runtime, monkeypatch, local_workspace, capsys):
    mix = {"T2": 4, "T6": 4, "T7": 2, "T8": 2, "T1": 1, "T3": 1, "T4": 1}
    generate = formal_v2.seed_tasks

    def toy_tasks(seed, target, work):
        tasks = generate(seed, target, work)
        selected = []
        for kind, count in mix.items():
            matching = [task for task in tasks if task.type == kind]
            selected.extend(matching[:count])
        return selected

    monkeypatch.setattr(formal_v2, "seed_tasks", toy_tasks)
    for kind, count in mix.items():
        monkeypatch.setitem(formal_v2.TASK_MIX, kind, count)
    root = tmp_path / "formal"
    frozen = _freeze(root, monkeypatch, "--reps", "1", "--tech", "recursive=on,resolve=on,protocol=v2", "--budget", "0")
    for (group, _), techniques in frozen.plan.techniques.items():
        expected = "on" if group == "C" else "off"
        assert techniques.recursive == techniques.resolve == expected
    seed_tasks = {seed: {task.id: task for task in frozen.read_seed(seed)[1]} for seed in SEEDS}
    first_task = next(task.id for task in seed_tasks[SEEDS[0]].values() if task.type == "T2")
    retry = (SEEDS[0], f"B0-{first_task}-r0")
    gateways = {}
    called = Counter()

    class Metered(FakeClient):
        def __init__(self, seed, ledger, windows):
            super().__init__()
            self.seed, self.ledger, self.windows = seed, ledger, windows
            self.reply_lock = Lock()

        def chat(self, messages, *, run_id, window, **kwargs):
            parent, _, helper = run_id.partition(".")
            group, task_id = parent.split("-", 1)
            task = seed_tasks[self.seed][task_id.rsplit("-r", 1)[0]]
            assert self.windows[parent] == window
            if group in {"C", "C1"}:
                assert self.ledger.run_caps(parent) == frozen.plan.core_caps
            key = self.seed, run_id
            called[key] += 1
            if key == retry and called[key] == 1:
                self.ledger.record({"run_id": run_id, "window": window, "status": 429})
                raise LLMError("simulated rate limit")
            if helper:
                assert helper == "verify" and group == "C" and task.type == "T7"
                reply = json.dumps({"verdict": "undecidable"})
            elif task.type in formal_v2.QA_KINDS:
                correct = task.type in {"T2", "T7"} and group != "C1"
                if task.type in {"T6", "T7"}:
                    value = task.meta["violations"] if correct else []
                else:
                    value = task.answer + (not correct)
                if group in {"C", "C1"}:
                    reply = json.dumps({"action": "answer", "value": value})
                else:
                    text = json.dumps(value) if isinstance(value, list) else str(value)
                    reply = f"ANSWER={text}"
                if group == "B0":
                    [msg] = messages
                    assert task.prompt in msg["content"]
                    if task.type == "T7":
                        assert "### docs/" in msg["content"] and "### config/" in msg["content"]
                    if task.type == "T2":
                        assert "### tests/test_visible.py" in msg["content"]
            elif group == "C":
                self.ledger.record({"run_id": run_id, "window": window, "status": 200,
                                    "prompt_tokens": 100, "completion_tokens": 5})
                raise LLMError("simulated unsuccessful edit")
            else:
                reply = "Edited the checkout."
            with self.reply_lock:
                self.replies.append(reply)
                result = super().chat(messages, run_id=run_id, window=window, **kwargs)
            self.ledger.record({"run_id": run_id, "window": window, "status": 200,
                                "prompt_tokens": estimate_prompt({"messages": messages}),
                                "completion_tokens": result.usage["completion_tokens"]})
            return result

    def gateway(port, key, ledger, budget, *, profile, cancelled, job_windows, estimate_unmetered):
        assert profile.free and budget == 0 and estimate_unmetered
        seed = int(ledger.path.parent.name.removeprefix("seed-"))
        port = 31000 + len(gateways)
        gateways[port] = Metered(seed, ledger, job_windows)
        return nullcontext(SimpleNamespace(server_port=port, serve_forever=lambda **_: None, shutdown=lambda: None))

    class FakeKernel:
        def __init__(self, client):
            self.client = client

        def run(self, workdir, prompt, cfg, *, run_id):
            task = seed_tasks[self.client.seed][run_id.removeprefix("B-").rsplit("-r", 1)[0]]
            if task.type in formal_v2.EDIT_KINDS:
                assert cfg.tools is None and not (workdir / "tests" / "_hidden").exists()
                apply_patches(workdir, task.meta["reference_patch"], label=task.id)
            else:
                assert cfg.tools == "read,grep,find,ls"
            reply = self.client.chat([{"role": "user", "content": prompt}], run_id=run_id, window=cfg.window)
            return AgentResult(reply.text, 0, 0.01, workdir / "fake.log", False)

    monkeypatch.setattr(cli_run, "make_server", gateway)
    monkeypatch.setattr(cli_run, "ProxyClient", lambda *, port, **_: gateways[port])
    monkeypatch.setattr(KernelSelection, "create", lambda _, port, *args, **kwargs: FakeKernel(gateways[port]))

    assert _command("check", root) == 0 and not gateways
    assert _command("run", root) == 0
    assert [client.seed for client in gateways.values()] == list(SEEDS)
    assert sum(count for (_, run_id), count in called.items() if "." not in run_id) == 162
    assert called[retry] == 1 and any(run_id.endswith(".verify") for _, run_id in called)
    first_calls = called.copy()
    for seed in SEEDS:
        path, tasks = frozen.read_seed(seed)
        kind = {task.id: task.type for task in tasks}
        rows = read_results(path.with_name("results.jsonl"))
        assert len(rows) == 54
        assert sum(row.success for row in rows if row.group == "B" and kind[row.task_id] in formal_v2.EDIT_KINDS) == 3
        assert {row.group for row in rows if kind[row.task_id] in formal_v2.EDIT_KINDS} == {"B", "C"}
        assert all(row.meta["formal_protocol_sha256"] == frozen.settings.sha256 for row in rows)
        assert all(row.meta["techniques"] == frozen.plan.techniques[row.group, kind[row.task_id]].to_dict()
                   for row in rows)
        assert not {MODEL_ID, PROFILE} & set(path.with_name("exp.json").read_text(encoding="utf-8").split('"'))
    first = frozen.read_seed(SEEDS[0])[0].with_name("results.jsonl")
    assert next(row for row in read_results(first) if row.run_id == retry[1]).error == "infra: upstream 429"
    with first.open("ab") as stream:
        stream.write(b'{"run_id":')
    (runtime.checkout / "notes.md").write_text("Notes before resuming\n", encoding="utf-8", newline="\n")
    _commit(runtime.checkout, "notes.md")
    assert _command("run", root) == 0
    assert [client.seed for client in gateways.values()] == list(SEEDS) * 2
    assert called == first_calls + Counter({retry: 1})
    rows = [row for row in read_results(first) if row.run_id == retry[1]]
    assert len(rows) == 2 and rows[-1].success

    assert _command("report", root) == 0
    report = (root / "report.md").read_text(encoding="utf-8")
    assert report.startswith("通过，因为") and report.count("| ✓ |") == 5
    assert "| 问答合计 | C vs B | 36 | 50.0% / 50.0% | 18 | 18 |" in report
    assert "| 问答合计 | C vs B0 | 36 | 50.0% / 50.0% |" in report
    assert "| 修改合计 | C vs B | 9 | 0.0% / 100.0% |" in report
    assert "## 结论的适用范围" in report
    capsys.readouterr()


@pytest.mark.parametrize("accept", (False, True))
def test_estimated_usage_requires_frozen_opt_in(tmp_path, runtime, monkeypatch, accept):
    root = tmp_path / "formal"
    frozen = _freeze(root, monkeypatch, "--reps", "1", *(["--accept-estimated"] if accept else []))
    assert frozen.accept_estimated is accept
    cases = {seed: frozen.read_seed(seed) for seed in SEEDS}
    for seed, (path, tasks) in cases.items():
        rows = []
        ledger = Ledger(path.with_name("ledger.jsonl"))
        for task in tasks:
            for group in frozen.settings.groups:
                technique = frozen.plan.techniques.get((group, task.type))
                if technique is None:
                    continue
                window, prompt = (BIG, 21_000) if group == "B0" else (BIG if group == "B" else SMALL, 100)
                run_id = f"{group}-{task.id}-r0"
                ledger.record({"run_id": run_id, "window": window, "status": 200,
                               "prompt_tokens": prompt, "completion_tokens": 4})
                meta = frozen.plan.identity() | {
                    "git_commit": frozen.settings.code_commit, "kernel": "pi", "kernel_version": "1.5.2",
                    "isolation": "none", "techniques": technique.to_dict(),
                    "max_delivered_tokens": prompt + 4, "accepted_max_prompt_tokens": prompt,
                }
                rows.append(RunResult(task.id, group, run_id, task.type in {"T2", "T7"}, n_calls=1, meta=meta))
        # A call from an earlier interrupted attempt can still have used an estimate.
        ledger.record({"run_id": rows[0].run_id, "window": SMALL, "status": 200,
                       "prompt_tokens": 100, "completion_tokens": 4, "unmetered": True,
                       "usage_estimated": True})
        write_jsonl(path.with_name("results.jsonl"), rows)

    report = build_formal_report(frozen, cases)
    assert report.startswith("通过，因为" if accept else "未决定，因为窗口用量含估算")
    assert f"| 窗口合规 | {'✓' if accept else '✗'} | estimated（估算）" in report
    assert "未计量" in report and "估算" in report.splitlines()[0]
    if accept:
        # The opt-in never excuses a recorded delivery over its window.
        path, tasks = cases[SEEDS[0]]
        Ledger(path.with_name("ledger.jsonl")).record({"run_id": f"C-{tasks[0].id}-r0", "window": SMALL,
                                                     "status": 200, "prompt_tokens": SMALL, "completion_tokens": 1})
        assert build_formal_report(frozen, cases).startswith("未决定，因为窗口合规")


@pytest.mark.parametrize(("case", "decision"), [
    ("both", "通过"), ("inferior-b", "不通过"), ("inferior-b0", "不通过"),
    ("inconclusive", "未决定"), ("floor", "未决定"), ("ceiling", "未决定"), ("too-few", "未决定"),
])
def test_decision_uses_both_primary_comparisons(tmp_path, case, decision):
    from ases.bench.protocol import load_protocol

    settings = replace(load_protocol(config.REPO_ROOT / "bench" / "protocols" / "ecc-v1.json"), n_boot=1000)
    units = []
    for seed in range(3):
        for number in range(12 if case != "too-few" else 9):
            c = 0.0 if case == "floor" else 1.0 if case == "ceiling" else float(number % 2)
            b = 1.0 if case == "inferior-b" or case == "inconclusive" and number == 0 and seed == 0 else c
            b0 = 1.0 if case == "inferior-b0" else c
            units.append(_Unit(seed, "T2", {"C": c, "B": b, "B0": b0}, {}))
    _, verdicts = _comparison_rows(settings, "问答", settings.primary, units)
    protocol = SimpleNamespace(accept_estimated=False)
    assert _headline(protocol, [_Gate("complete", True, "")], verdicts, False).startswith(decision + "，")
    assert _headline(protocol, [_Gate("complete", False, "")], verdicts, False).startswith("未决定，因为")
