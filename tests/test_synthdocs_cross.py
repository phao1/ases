"""Validate the published suite against a separate evaluator of its written sources."""

import ast
import json
import re
import sys
import tomllib
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path

import pytest

from ases import cli
from ases.agents.isolation import run_test_process
from ases.bench.grade import grade
from ases.bench.runners import RunContext, run_one, task_prompt
from ases.bench.schema import read_tasks, write_jsonl
from ases.bench.synth.tasks import prepare_workdir
from ases.bench.synthdocs import generate
from ases.core.orchestrator import Budgets, build_index
from ases.core.techniques import Techniques
from ases.gateway.client import FakeClient
from ases.index.partition import regions
from ases.knowledge.address import Address
from ases.knowledge.spans import SourceReader
from ases.ledger import Ledger

SUITE = Path(__file__).resolve().parents[1] / "bench/data/synthdocs/cross/tasks.jsonl"


def _table(root, name, heading):
    text = (root / "docs" / name).read_text(encoding="utf-8")
    section = text.split(f"\n## {heading}\n", 1)[1].split("\n## ", 1)[0]
    header, separator, *rows = [list(map(str.strip, line.strip("|").split("|")))
                                 for line in section.splitlines() if line.startswith("|")]
    assert set(separator) == {"---"}
    return [dict(zip(header, row, strict=True)) for row in rows]


@dataclass(frozen=True)
class _Decision:
    profile: str
    market: str
    tier: str
    category: str
    release: str
    campaign: str
    cap: int
    stack: bool
    stage: str

    @property
    def call(self):
        return dict(market=self.market, tier=self.tier, category=self.category,
                    release=self.release, campaign=self.campaign)


def _decisions(root):
    docket = (root / "docs/deployment/docket.md").read_text(encoding="utf-8")
    cutoff = re.search(r"as of (\d{4}-\d{2}-\d{2})\.", docket)[1]
    pricing = (root / "docs/policy/pricing.md").read_text(encoding="utf-8")
    allowance = int(re.search(r"a cap (\d+) percentage points higher", pricing)[1])
    keys = {row["Release label"]: row["Overlay ID"]
            for row in _table(root, "deployment/docket.md", "Live selection")}
    aliases = {(row["Kind"], row["Counter label"]): row["API value"]
               for row in _table(root, "checkout/glossary.md", "API vocabulary")}
    rules = {row["Market"]: row for row in _table(root, "policy/pricing.md", "Baselines")}
    amendments, corrections = defaultdict(list), defaultdict(list)
    for row in _table(root, "policy/amendments.md", "Revisions"):
        if row["Status"] == "approved" and row["Starts"] <= cutoff:
            amendments[row["Market"]].append(row)
    for row in _table(root, "policy/errata.md", "Corrections"):
        if row["Status"] == "approved" and row["Starts"] <= cutoff:
            corrections[row["Market"], row["Amends"]].append(row)
    campaigns = {(row["Market"], row["Tier"], row["Category"]): row
                 for row in _table(root, "campaigns/offer-policy.md", "Enrollment")}

    for row in _table(root, "checkout/profiles.md", "Supported profiles"):
        market, tier, category = (row[field] for field in ("Market", "Tier", "Category"))
        campaign = campaigns[market, tier, category]
        baseline = rules[market]
        selected, hold, stage = baseline, False, "baseline"
        for amendment in sorted(amendments[market], key=lambda rule: rule["Starts"]):
            selected, hold, stage = amendment, amendment["Offer hold"] == "yes", "amendment"
        if stage == "amendment":
            for correction in sorted(corrections[market, selected["Amendment"]], key=lambda rule: rule["Starts"]):
                if correction["Starts"] >= selected["Starts"]:
                    # The winning correction replaces, rather than accumulates, earlier clearances.
                    active_correction = correction
                    stage = "correction"
            if stage == "correction":
                selected = active_correction
                hold = hold and selected["Clearance"] != "yes"
        cap = int(selected["Member cap"]) + (allowance if tier != baseline["Protected tier"] else 0)
        yield _Decision(row["Portal label"], aliases["market", market], aliases["tier", tier],
                        aliases["category", category], keys[selected["Release label"]],
                        aliases["campaign", campaign["Offer label"]], cap,
                        campaign["Stack enrollment"] == "yes" and not hold, stage)


_EXECUTE = """\
import json
import sys
from shop.live_checkout import checkout_terms, discount_percent, quote

answers = []
for unit, units, args in json.load(sys.stdin):
    terms = checkout_terms(args['tier'], args['release'], args['campaign'])
    answers.append([*terms, discount_percent(**args), quote(unit, units, **args)])
json.dump(answers, sys.stdout)
"""


class _Evaluator:
    def __init__(self, root):
        self.root = root
        self.profiles = {decision.profile: decision for decision in _decisions(root)}
        assert len(self.profiles) == 24
        self.overlays = tomllib.loads((root / "config/release-overlays.toml").read_text(encoding="utf-8"))
        code = ast.parse((root / "shop/live_checkout.py").read_text(encoding="utf-8"))
        [value] = (node.value for node in code.body if isinstance(node, ast.Assign)
                   and any(isinstance(target, ast.Name) and target.id == "DEFAULT_HANDLING" for target in node.targets))
        self.handling_default = ast.literal_eval(value)

    def _run(self, cases):
        result = run_test_process([sys.executable, "-B", "-c", _EXECUTE], cwd=self.root, env={}, text=True,
                                input=json.dumps(cases), capture_output=True, timeout=15, check=True, encoding="utf-8")
        return json.loads(result.stdout)

    def _settle(self, unit, count, percent, release):
        settings = self.overlays[release]["settlement"]
        subtotal = unit * count
        discounted = subtotal - divmod(subtotal * percent, 100)[0]
        step = settings["quantum_cents"]
        increments, residue = divmod(discounted + settings.get("handling_cents", self.handling_default), step)
        return (increments + bool(residue)) * step

    def audit(self):
        unit, count = 12_389, 3
        cases = [(unit, count, profile.call) for profile in self.profiles.values()]
        observed = self._run(cases)
        violations, member_terms = {}, {}
        for profile, (member, offer, stack, discount, quote) in zip(self.profiles.values(), observed, strict=True):
            deploy = self.overlays[profile.release]
            prefix = f"key:config/release-overlays.toml#{profile.release}"
            faults = set()
            assert member == deploy["membership"][profile.tier] and offer == deploy[profile.campaign]["percent"] > 0
            if member > profile.cap:
                faults.add(f"{prefix}.membership.{profile.tier}")
            if stack != profile.stack:
                faults.add(f"{prefix}.{profile.campaign}.stack")
            if discount != (member + offer if stack else max(member, offer)):
                faults.add(f"shop.live_checkout.combine_{profile.market}_offer")
            assert quote == self._settle(unit, count, discount, profile.release)
            member_terms[profile] = member
            violations[profile] = faults
        # Every actually failing tuple has a live neighbour differing in just one field,
        # including compliant settings with the same percentage as the cap violations.
        for profile, faults in violations.items():
            for fault in faults:
                if fault.startswith("key:"):
                    [control] = (p for p in violations if p.market == profile.market and p.category == profile.category
                                 and p.tier != profile.tier)
                    assert member_terms[control] == member_terms[profile]
                else:
                    [control] = (p for p in violations if p.market == profile.market and p.tier == profile.tier
                                 and p.category != profile.category)
                assert not violations[control]
        return set().union(*violations.values())

    def quote(self, prompt):
        label, units, cents = re.search(r"profile `([^`]+)` and buys (\d+) units priced at (\d+) cents", prompt).groups()
        profile, units, unit = self.profiles[label], int(units), int(cents)
        settings = self.overlays[profile.release]
        member = settings["membership"][profile.tier]
        offer = settings[profile.campaign]["percent"]
        expected = self._settle(unit, units, sum((member, offer)) if profile.stack else max(member, offer), profile.release)
        [[actual_member, actual_offer, actual_stack, _, actual]] = self._run([(unit, units, profile.call)])
        assert (actual_member, actual_offer, actual_stack, actual) == (member, offer, profile.stack, expected)
        explicit_fee = "handling_cents" in settings["settlement"]
        alternatives = [overlay for key, overlay in self.overlays.items() if key.startswith(profile.market + "_")]
        assert any(("handling_cents" in overlay["settlement"]) != explicit_fee for overlay in alternatives)
        return expected, profile.stage, explicit_fee


def _assert_evidence(task, root, index, small_regions):
    reader = SourceReader(root, index.graph, strict_lines=True)
    owners = [{path: region.id for region in directory for path in region.files}
              for directory in (index.regions, small_regions)]
    items = task.meta["truth_items"]
    spans = [[reader.read(Address.parse(value)) for value in item["addresses"]] for item in items]
    assert all(lo < hi for group in spans for source in group for lo, hi in source.spans)
    paths = [{source.file.name for source in group} for group in spans]
    evidence_sets = paths if task.type == "T7" else [set().union(*paths)]
    for files in evidence_sets:
        assert len(files) >= 3
        assert all(len({owner[file] for file in files}) >= task.meta["min_regions"] for owner in owners)


def test_published_cross_suite_is_seeded_and_reproducible(tmp_path):
    generated = tmp_path / "tasks.jsonl"
    assert cli.main(["bench", "gen-synthdocs", "--suite", "cross", "--out", str(generated)]) == 0
    assert generated.read_bytes() == SUITE.read_bytes()
    tasks = read_tasks(generated)
    assert len({task.id for task in tasks}) == 40
    assert Counter(task.type for task in tasks) == {"T7": 16, "T8": 24}
    assert sorted(Counter(task.repo_seed for task in tasks).values()) == [10] * 4
    assert {task.repo_tokens for task in tasks} == {150_000}
    assert {task.meta["family"] for task in tasks} == {"cross"}

    scaled = tmp_path / "scaled.jsonl"
    assert cli.main(["bench", "gen-synthdocs", "--suite", "cross", "--tokens", "900k", "--out", str(scaled)]) == 0
    for base, large in zip(tasks, read_tasks(scaled), strict=True):
        assert large.repo_tokens == 900_000 and base.id == large.id
        assert (base.meta, base.prompt, base.answer) == (large.meta, large.prompt, large.answer)


@pytest.mark.parametrize("seed", sorted({task.repo_seed for task in read_tasks(SUITE)}))
def test_cross_suite_ground_truth_compliance_and_regions(tmp_path, seed):
    tasks = [task for task in read_tasks(SUITE) if task.repo_seed == seed]
    first = generate(seed, 150_000, tmp_path / "one", suite="cross")
    second = generate(seed, 150_000, tmp_path / "two", suite="cross")
    assert first == second and 145_000 <= first.actual_tokens <= 155_000
    assert all((tmp_path / "one" / path).read_bytes() == (tmp_path / "two" / path).read_bytes()
               for path in (*first.files, ".synth_meta.json"))

    quotes = [task for task in tasks if task.type == "T8"]
    pristine = prepare_workdir(quotes[0], tmp_path / "pristine")
    evaluator = _Evaluator(pristine)
    assert evaluator.audit() == set()
    states, explicit_fees = set(), set()
    repos = {pristine: build_index(pristine, llm=None, run_id="check", window=100_000, profile="knowledge")}
    all_text = [(pristine / name).read_text(encoding="utf-8") for name in first.files]
    for task in tasks:
        if task.type == "T7":
            root = prepare_workdir(task, tmp_path / task.id)
            actual = _Evaluator(root).audit()
            repos[root] = build_index(root, llm=None, run_id="check", window=100_000, profile="knowledge")
            assert actual == set(task.meta["violations"]) == {i["item"] for i in task.meta["truth_items"]}
            assert 3 <= len(actual) <= 6
            assert {item.split(":", 1)[0] == "key" for item in actual} == {False, True}
            assert all(item not in task_prompt(task) for item in actual)
            assert grade(task, f"ANSWER={json.dumps(sorted(actual))}", root)[0]
        else:
            root = pristine
            answer, stage, explicit_fee = evaluator.quote(task.prompt)
            assert answer == task.answer
            assert task.k == task.meta["hops"] == len(task.meta["truth_items"])
            assert 5 <= task.k <= 9
            assert str(answer) not in task.prompt and all(str(answer) not in content for content in all_text)
            assert grade(task, f"ANSWER={answer}", root)[0]
            states.add(stage)
            explicit_fees.add(explicit_fee)
        index = repos[root]
        small = regions(index.knowledge.graph, cap_tokens=Budgets.for_window(30_000).region_cap)
        _assert_evidence(task, root, index, small)
    assert states == {"baseline", "amendment", "correction"}
    assert explicit_fees == {False, True}


@pytest.mark.parametrize("protocol", ("v1", "v2"))
def test_cross_fidelity_reports_addressed_handoffs_for_both_groups(tmp_path, protocol):
    suite = read_tasks(SUITE)
    audit, quote = (next(task for task in suite if task.type == kind) for kind in ("T7", "T8"))
    exp = tmp_path / protocol
    rows = []

    def action(name, scratchpad="", **args):
        return json.dumps({"action": name, "scratchpad": scratchpad, "args": args})

    for group in ("C", "C1"):
        for task in (audit, quote):
            truth = task.meta["truth_items"]
            primary = [item["addresses"][0] for item in truth]
            script = [action("read", address=address) for address in primary]
            note = "\n".join(item["item"] for item in truth)
            if protocol == "v2" and task.type == "T7":
                script.extend(action("board", op="note", text="Policy deviation", addresses=[address],
                                     item=item["item"], polarity="positive")
                              for address, item in zip(primary, truth, strict=True))
                script.append(action("board", op="verify", id="c000001", reason="Confirmed in the original source"))
            script.append(action("calc", scratchpad=note, expr="1+1"))
            value = task.meta["violations"] if task.type == "T7" else task.answer + (group == "C1")
            script.append(action("answer", value=value, evidence=primary[:1]))
            llm = FakeClient(script)
            context = RunContext(exp, Ledger(exp / "ledger.jsonl"), llm, None, small_window=100_000,
                                 record_handoffs=True, techniques=Techniques(protocol=protocol))
            row = run_one(group, task, context)
            assert row.success is (group == "C" or task.type == "T7"), row.error
            assert row.meta["protocol"] == protocol and row.meta["techniques"]["index"] == "knowledge"
            rows.append(row)

    (exp / "exp.json").write_text(json.dumps({"tasks": str(SUITE)}), encoding="utf-8", newline="\n")
    write_jsonl(exp / "results.jsonl", rows)
    assert cli.main(["fidelity", "--exp", str(exp)]) == 0
    report = json.loads((exp / "fidelity.json").read_text(encoding="utf-8"))
    assert set(report["by_protocol"][protocol]["groups"]) == {"C", "C1"}
    for row in rows:
        run = report["runs"][row.run_id]
        assert run["mode"] == "handoff"
        assert run["funnel"] == {"s1": len(run["items"]), "s2": len(run["items"]), "s3": len(run["items"]),
                                 "s4": len(run["items"]) if row.success else 1}
        if run["task_type"] == "T7" and protocol == "v2":
            assert set(run["unverified_items"]) == set(audit.meta["violations"][1:])
