import configparser
import hashlib
import json
import re
import sys
import tomllib

import pytest

from ases import cli
from ases.agents.isolation import run_test_process
from ases.bench.fidelity_code import CodeItems
from ases.bench.grade import grade
from ases.bench.schema import Task, read_tasks
from ases.bench.synth.tasks import prepare_workdir
from ases.bench.synthdocs import generate, make_tasks
from ases.index.codegraph import build
from ases.knowledge.address import Address
from ases.knowledge.spans import SourceReader


def _tree_hash(root):
    digest = hashlib.sha256()
    for file in sorted(root.rglob("*")):
        if file.is_file():
            digest.update(file.relative_to(root).as_posix().encode() + b"\0" + file.read_bytes() + b"\0")
    return digest.hexdigest()


def test_deterministic_tree_and_dev_cli(tmp_path):
    hashes = []
    for seed in (9, 101):
        first, second = tmp_path / str(seed), tmp_path / f"again-{seed}"
        meta = generate(seed, 8_000, first)
        assert meta == generate(seed, 8_000, second)
        hashes.append(_tree_hash(first))
        assert hashes[-1] == _tree_hash(second)
        assert 0.20 <= meta.doc_tokens / meta.actual_tokens <= 0.30
        assert {p.suffix for p in (first / "config").iterdir()} == {".ini", ".json", ".toml"}
    assert hashes[0] != hashes[1]

    out = tmp_path / "dev"
    args = ["bench", "gen-synthdocs", "--seed", "9", "--tokens", "150k"]
    assert cli.main([*args, "--out", str(out)]) == 0
    second = tmp_path / "again.jsonl"
    assert cli.main([*args, "--out", str(second)]) == 0
    assert (out / "tasks.jsonl").read_bytes() == second.read_bytes()
    assert read_tasks(second) == make_tasks(9, 150_000)
    assert all(not p.name.startswith("heldout") for p in out.iterdir())


def _settings(path):
    text = path.read_text(encoding="utf-8")
    if path.suffix == ".json":
        return json.loads(text)
    if path.suffix == ".toml":
        return tomllib.loads(text)
    parser = configparser.ConfigParser()
    parser.read_string(text)
    return {section: {k: json.loads(v) for k, v in parser[section].items()} for section in parser.sections()}


_EXECUTE = """
import importlib
import json
import sys

result = []
for domain, market, tier, category, unit_cents, units, promotion in json.load(sys.stdin):
    code = importlib.import_module(f'shop.{domain}_pricing')
    result.append([code.tier_rate(market, tier), code.discount_percent(market, tier, category, True),
                   code.quote(unit_cents, units, market=market, tier=tier, category=category, promotion=promotion)])
json.dump(result, sys.stdout)
"""


def _run_code(root, profiles):
    result = run_test_process([sys.executable, "-B", "-c", _EXECUTE], cwd=root, env={},
                            text=True, input=json.dumps(profiles), capture_output=True, check=True, timeout=10, encoding="utf-8")
    return json.loads(result.stdout)


def _audit_from_files(root, *, include_deprecated=False):
    profiles, policies, paths = [], {}, {}
    for spec in sorted((root / "docs").glob("*/spec.md")):
        domain = spec.parent.name
        [paths[domain]] = (root / "config").glob(f"{domain}.*")
        text = spec.read_text(encoding="utf-8")
        assert "已废弃 / deprecated" in text
        if not include_deprecated:
            text = text.split("## 已废弃 / deprecated", 1)[0]
        policies[domain] = re.findall(
            r"\| [A-Z-]+ \| `([a-z]+)` \| (tier|category) `([a-z]+)` \| (at most \d+ %|stacking \w+) \|", text,
        )
        assert len(policies[domain]) >= 4
        profiles.extend((domain, market, tier, category, 1_189, 3, True) for market, tier, category in
                        re.findall(r"\| \w+ \| `(\w+)` \| `(\w+)` \| `(\w+)` \| `(?:true|false)` \|", text))

    violations = set()
    combined = set()
    for profile, (member, effective, _) in zip(profiles, _run_code(root, profiles), strict=True):
        domain, market, tier, category, *_ = profile
        config_path = paths[domain]
        settings = _settings(config_path)
        prefix = f"key:{config_path.relative_to(root).as_posix()}#"
        rate_key, stack_key, offer_key = f"{market}_{tier}", f"{market}_stack_enabled", f"{market}_{category}"
        rate, offer = settings["rates"][rate_key], settings["promotions"][offer_key]
        stack = settings["promotions"][stack_key]
        for region, applies_to, label, requirement in policies[domain]:
            if region != market:
                continue
            if applies_to == "tier" and label == tier:
                cap = int(requirement.split()[2])
                if member > cap:
                    item = prefix + "rates." + rate_key if rate > cap else f"shop.{domain}_pricing.tier_rate"
                    violations.add(item)
            if applies_to == "category" and label == category:
                needs_stack = requirement.endswith("required")
                assert member > 0 and offer > 0
                if effective != (member + offer if needs_stack else max(member, offer)):
                    if stack != needs_stack:
                        violations.add(prefix + "promotions." + stack_key)
                    else:
                        item = f"shop.{domain}_pricing.discount_percent"
                        violations.add(item)
                        combined.add(item)
    return violations, combined


def _quote_from_files(root, task):
    data = task.meta["input"]
    domain, label = data["domain"], data["profile"]
    spec = (root / f"docs/{domain}/spec.md").read_text(encoding="utf-8")
    row = re.search(rf"\| {re.escape(label)} \| `(\w+)` \| `(\w+)` \| `(\w+)` \| `(true|false)` \|", spec)
    assert row
    market, tier, category, promo = row.groups()
    unit, quantity = data["unit_cents"], data["units"]
    [config] = (root / "config").glob(f"{domain}.*")
    assert label not in config.read_text(encoding="utf-8") and label not in (root / f"shop/{domain}_pricing.py").read_text(encoding="utf-8")
    settings = _settings(config)
    rate = settings["rates"][f"{market}_{tier}"]
    if promo == "true":
        offers = settings["promotions"]
        offer = offers[f"{market}_{category}"]
        rate = sum((rate, offer)) if offers[f"{market}_stack_enabled"] else max(rate, offer)
    subtotal = unit * quantity
    quote = subtotal - divmod(subtotal * rate, 100)[0]
    if service := settings.get("service"):
        count, remainder = divmod(quote + service["fee_cents"], service["round_to_cents"])
        quote = (count + bool(remainder)) * service["round_to_cents"]
    [[_, _, executed]] = _run_code(root, [(domain, market, tier, category, unit, quantity, promo == "true")])
    assert quote == executed
    return executed


@pytest.mark.parametrize("seed", (17, 29))
def test_files_independently_reproduce_policy_and_calculation_truth(tmp_path, seed):
    tasks = make_tasks(seed, 8_000)
    clean = prepare_workdir(next(task for task in tasks if task.type == "T8"), tmp_path / "pristine")
    assert _audit_from_files(clean) == (set(), set())
    assert _audit_from_files(clean, include_deprecated=True)[0]
    code_and_config = set()
    for task in tasks:
        root = prepare_workdir(task, tmp_path / task.id) if task.type == "T7" else clean
        graph = build(root)
        reader = SourceReader(root, graph)
        items = CodeItems(task, graph)
        for item in items.truth:
            assert items.loaded(item, (item.primary,))
            assert items.loaded(item, (item.addresses[0],))
            for value in item.addresses:
                assert reader.read(Address.parse(str(value))).spans
        if task.type == "T7":
            actual, combined = _audit_from_files(root)
            code_and_config.update(combined)
            assert actual == set(task.meta["violations"]) == set(items.by_name)
            assert any(name.startswith("key:") for name in actual)
            assert any(name.startswith("shop.") for name in actual)
        else:
            assert task.answer == _quote_from_files(root, task)
            assert 3 <= task.k == len(items.truth) <= 8
            assert {Address.parse(str(item.addresses[0])).kind for item in items.truth} == {"heading", "key", "symbol"}
    assert code_and_config


def test_new_qa_grades_exact_items_and_final_integer(tmp_path):
    function = "shop.pricing.discount_percent"
    key = "key:config/us,ca prices.toml#rates.eu%2Emember"
    task = Task("audit", "T7", 1, 100, "Audit", meta={"violations": [function, key]})
    exact = json.dumps([key, function, key])
    assert grade(task, f'ANSWER=[]\n\n**ANSWER={exact}**', tmp_path)[0]
    assert not grade(task, f"ANSWER={json.dumps([key, 'pricing.discount_percent'])}", tmp_path)[0]
    assert not grade(task, f"ANSWER={json.dumps([key.upper(), function])}", tmp_path)[0]
    assert not grade(task, f"ANSWER={json.dumps([key, function, 'shop.pricing.quote'])}", tmp_path)[0]
    task.meta["violations"] = []
    assert grade(task, "ANSWER=[]", tmp_path)[0]
    assert not grade(task, "No violations", tmp_path)[0]
    quote = Task("quote", "T8", 1, 100, "Quote", answer=1_234)
    assert grade(quote, "ANSWER=1\nANSWER=1,234", tmp_path)[0]
    assert not grade(quote, "ANSWER=1234.50", tmp_path)[0]
    assert not grade(quote, "ANSWER=1234\nANSWER=1233", tmp_path)[0]
    assert not (tmp_path / "tests").exists()
