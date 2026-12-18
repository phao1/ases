"""Knowledge addresses, source adapters and mixed references."""

from pathlib import Path

import pytest

from ases import tokens
from ases.knowledge import Address, resolve
from ases.knowledge.graph import build
from ases.repository import MAX_SOURCE_BYTES


@pytest.mark.parametrize("value", [
    "shop/a.py", "shop/a.py:L10-42", "docs/rules.md#shipping/late-refunds",
    "sym:shop.a.quote", "key:settings.json#shipping.refund.limit",
    "docs/a%23b%3Ac.md#中文/some%2Fpart", "key:settings.json#quota%2Eusd.%00",
])
def test_address_round_trip(value: str) -> None:
    address = Address.parse(value)
    assert str(address) == address.format() == value
    assert Address.parse(address.format()) == address


@pytest.mark.parametrize("value", [
    "", "../a.py", "/a.py", "a//b", "a.py:L10-2", "a.py:L0-2",
    "a.md#x//y", "a.md#", "sym:", "key:a.json", "key:a.json#a..b",
])
def test_reject_invalid_or_noncanonical_addresses(value: str) -> None:
    with pytest.raises(ValueError):
        Address.parse(value)


@pytest.fixture
def mixed(tmp_path: Path) -> Path:
    files = {
        "pkg/billing.py": "from .money import base\n\ndef quote():\n    return base() - 5\n",
        "pkg/money.py": "def base():\n    return 10\n",
        "guide/rules.md": (
            "A project note.\n# Shipping\n## Refund Rule\nThe function \x60billing.quote\x60 must return zero.\n"
            "Details in [Money](../notes.rst#money) and [override](../settings.json).\n"
            "\x60\x60\x60python\n# a comment inside a fence\n\x60\x60\x60\n"
            "## Refund Rule\nFollow [the first rule](#refund-rule) and pkg/money.py.\n"
        ),
        "notes.rst": "Money\n=====\nDetails for \x60\x60pkg.money.base\x60\x60.\n\nUnits\n-----\nAlways use cents.\n",
        "summary.txt": "Operations\n==========\nSee guide/rules.md#shipping/refund-rule.\n",
        "settings.json": '{"refund": {"limit": 5, "handler": "pkg.billing.quote"}, "quota.usd": 9}',
        "settings.toml": '[shipping]\nrule = """\nordinary content\nfake = 0\n"""\n[shipping.cap]\nvalue = 5\n',
        "settings.yaml": "shipping:\n  cap:\n    value: 5\n  handler: pkg.billing.quote\nactive: true\n",
        "config.ini": "[refund]\nmode = pkg.billing.quote\n   extra\n[other]\nlimit = 7\n",
        "output.log": "Job completed and wrote pkg/money.py.\n",
        "fallback.yaml": "items:\n  - x\n  - y\n",
        "raw.go": "package example\n",
        "broken.py": "def not_valid(!!\n",
    }
    for name, content in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8", newline="\n")
    return tmp_path


def test_sources_and_cross_kind_edges(mixed: Path) -> None:
    graph = build(mixed)
    units = {path: {unit.address: unit for unit in entries} for path, entries in graph.units.items()}
    symbol = units["pkg/billing.py"]["sym:pkg.billing.quote"]
    assert symbol.title == "def quote()" and symbol.refs == ["sym:pkg.money.base"]
    assert graph.edges["pkg/billing.py"]["pkg/money.py"] == 2  # import and call
    rule = units["guide/rules.md"]["guide/rules.md#shipping/refund-rule"]
    assert list(units["guide/rules.md"]) == [
        "guide/rules.md:L1-1", "guide/rules.md#shipping", rule.address,
        "guide/rules.md#shipping/refund-rule-1",
    ]
    assert rule.refs == ["sym:pkg.billing.quote", "notes.rst#money", "settings.json"]
    duplicate = units["guide/rules.md"]["guide/rules.md#shipping/refund-rule-1"]
    assert duplicate.refs == [rule.address, "pkg/money.py"]
    assert graph.edges["guide/rules.md"] == {"pkg/billing.py": 1, "notes.rst": 1, "settings.json": 1, "pkg/money.py": 1}
    assert "notes.rst#money/units" in units["notes.rst"]
    assert units["summary.txt"]["summary.txt#operations"].refs == [rule.address]
    assert list(units["settings.json"]) == ["key:settings.json#refund", "key:settings.json#quota%2Eusd"]
    assert list(units["settings.toml"]) == ["key:settings.toml#shipping"]
    assert list(units["settings.yaml"]) == ["key:settings.yaml#shipping", "key:settings.yaml#active"]
    assert list(units["config.ini"]) == ["key:config.ini#refund", "key:config.ini#other"]
    assert all(graph.edges[name]["pkg/billing.py"] == 1 for name in ("settings.json", "settings.yaml", "config.ini"))
    assert units["output.log"]["log:output.log#summary"].kind == "log summary"
    assert graph.edges["output.log"] == {"pkg/money.py": 1}
    for name in ("fallback.yaml", "raw.go", "broken.py"):
        assert units[name][name].kind == "file"
    ranks = graph.pagerank()
    assert sum(ranks.values()) == pytest.approx(1)
    assert ranks["pkg/money.py"] > ranks["raw.go"]


@pytest.mark.parametrize(("value", "excerpt"), [
    ("pkg/billing.py", "4|     return base() - 5"),
    ("pkg/billing.py:L3-3", "3| def quote():"),
    ("sym:pkg.billing.quote", "4|     return base() - 5"),
    ("guide/rules.md#shipping/refund-rule", "4| The function"),
    ("notes.rst#money/units", "7| Always use cents."),
    ("summary.txt#operations", "3| See guide/rules.md"),
    ("key:settings.json#refund.limit", '1| "limit": 5'),
    ("key:settings.json#quota%2Eusd", '1| "quota.usd": 9'),
    ("key:settings.toml#shipping.cap.value", "7| value = 5"),
    ("key:settings.yaml#shipping.cap.value", "3|     value: 5"),
    ("key:config.ini#refund.mode", "3|    extra"),
])
def test_resolve_original_numbered_source(mixed: Path, value: str, excerpt: str) -> None:
    output = resolve(mixed, value)
    assert excerpt in output
    if value == "pkg/billing.py:L3-3":
        assert "return" not in output
    if value == "key:settings.json#refund.limit":
        assert "handler" not in output


def test_resolve_paginates_within_budget_and_preserves_long_lines(tmp_path: Path) -> None:
    line = "".join(chr(0x4e00 + i) for i in range(400))
    (tmp_path / "events.log").write_text(f"first\n{line}\nlast\n", encoding="utf-8", newline="\n")
    pages = []
    for page in range(1, 40):
        output = resolve(tmp_path, "events.log", max_tokens=53, page=page)
        assert tokens.estimate(output) <= 53
        pages.append(output)
        if "Next page" not in output:
            break
        assert f"page={page + 1}" in output
    assert len(pages) > 10
    assert "".join(row[3:] for page in pages for row in page.splitlines() if row.startswith("2| ")) == line
    assert "1| first" in pages[0] and "3| last" in pages[-1]
    assert "No page" in resolve(tmp_path, "events.log", max_tokens=53, page=len(pages) + 1)


def test_index_and_resolver_apply_source_policy(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    (root / "image.txt").write_bytes(b"\x00binary")
    (root / "large.log").write_text("x" * (MAX_SOURCE_BYTES + 1), encoding="utf-8", newline="\n")
    (root / "large.txt").write_text("x" * (MAX_SOURCE_BYTES + 1), encoding="utf-8", newline="\n")
    (root / "unlisted.ext").write_text("other", encoding="utf-8", newline="\n")
    # Oversized plain text is now indexed (fragmented) instead of being silently dropped.
    assert set(build(root).files) == {"large.log", "large.txt"}
    assert "1 lines" in resolve(root, "log:large.log#template/1")
    assert "No readable source" not in resolve(root, "large.txt")
    for path in ("image.txt", "unlisted.ext"):
        assert "No readable source" in resolve(root, path)
    assert "Invalid address" in resolve(root, "../elsewhere.md")


def test_index_and_resolver_skip_external_links(tmp_path, symlink):
    root = tmp_path / "repo"
    root.mkdir()
    external = tmp_path / "elsewhere.md"
    external.write_text("outside", encoding="utf-8", newline="\n")
    symlink(root / "link.md", external)
    assert not build(root).files
    assert "No readable source" in resolve(root, "link.md")


def test_rst_named_anchor_and_markdown_links(tmp_path: Path) -> None:
    (tmp_path / "one.rst").write_text("Links\n=====\nRead :ref:\x60billing-rule\x60.\n", encoding="utf-8", newline="\n")
    (tmp_path / "two.rst").write_text(".. _billing-rule:\n\nThe rule\n========\nKeep cents.\n", encoding="utf-8", newline="\n")
    (tmp_path / "topic (notes).md").write_text("# Review\nDraft.\n", encoding="utf-8", newline="\n")
    (tmp_path / "guide.md").write_text("# See also\n[Review](<topic (notes).md#review>)\n", encoding="utf-8", newline="\n")
    graph = build(tmp_path)
    assert graph.units["one.rst"][0].refs == ["two.rst#the-rule"]
    assert graph.units["guide.md"][0].refs == ["topic (notes).md#review"]


def test_toml_dotted_keys_and_inline_tables_have_source_addresses(tmp_path: Path) -> None:
    (tmp_path / "limits.toml").write_text('shipping."quota.usd" = { normal = 5 }\n', encoding="utf-8", newline="\n")
    assert '1| shipping."quota.usd" = { normal = 5 }' in resolve(
        tmp_path, "key:limits.toml#shipping.quota%2Eusd.normal"
    )


def test_knowledge_sources_follow_gitignore(tmp_path):
    import subprocess

    from ases.knowledge.sources import source_paths

    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "spec.md").write_text("# Spec\n", encoding="utf-8", newline="\n")
    (tmp_path / "scratch").mkdir()
    (tmp_path / "scratch" / "copy.py").write_text("x = 1\n", encoding="utf-8", newline="\n")
    (tmp_path / ".gitignore").write_text("scratch/\n", encoding="utf-8", newline="\n")
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    names = {path.relative_to(tmp_path).as_posix() for path in source_paths(tmp_path)}
    assert "docs/spec.md" in names and "scratch/copy.py" not in names


def test_oversized_python_is_fragmented_and_reads_back(tmp_path: Path) -> None:
    from ases.knowledge.spans import SourceReader

    text = "def a():\n    return 1\n\n" + "# padding line\n" * 16000 + "def b():\n    return 2\n"
    assert len(text.encode("utf-8")) > MAX_SOURCE_BYTES
    (tmp_path / "big.py").write_text(text, encoding="utf-8", newline="\n")
    graph = build(tmp_path)
    units = graph.units["big.py"]
    assert len(units) >= 2
    assert all(unit.address.startswith("big.py:L") for unit in units)
    reader = SourceReader(tmp_path, graph)
    original = text.splitlines(keepends=True)
    for unit in units:
        address = Address.parse(unit.address)
        loaded = reader.read(address)
        start, end = loaded.spans[0]
        assert loaded.file.text[start:end] == "".join(original[address.start - 1:address.end])


def test_oversized_plain_text_is_fragmented_and_resolvable(tmp_path: Path) -> None:
    text = "".join(f"row {i}\n" for i in range(1, 30_001))
    assert len(text.encode("utf-8")) > MAX_SOURCE_BYTES
    (tmp_path / "big.txt").write_text(text, encoding="utf-8", newline="\n")
    graph = build(tmp_path)
    addresses = [unit.address for unit in graph.units["big.txt"]]
    assert addresses[0] == "big.txt:L1-200"
    assert all(value.startswith("big.txt:L") for value in addresses)
    assert "1| row 1" in resolve(tmp_path, "big.txt")


def test_oversized_markdown_is_fragmented_by_headings(tmp_path: Path) -> None:
    padding = "filler line\n" * 20_000
    text = "# Alpha\nalpha body\n" + padding + "# Beta\nbeta body\n"
    assert len(text.encode("utf-8")) > MAX_SOURCE_BYTES
    (tmp_path / "big.md").write_text(text, encoding="utf-8", newline="\n")
    graph = build(tmp_path)
    addresses = {unit.address for unit in graph.units["big.md"]}
    assert any(value.startswith("big.md#") for value in addresses)
    assert "beta body" in resolve(tmp_path, "big.md#beta")


def test_tree_titles_describe_contents_not_first_file():
    from ases.knowledge.tree import describe

    sizes = {"src/a/x.py": 10, "src/a/y.py": 10, "src/a/README.md": 5, "tests/test_x.py": 1}
    assert describe(["src/a/x.py"], sizes) == "src/a/x.py"
    assert describe(["src/a/x.py", "src/a/y.py", "src/a/README.md"], sizes) == "src/a/ (x, y, README) · 3 files (2 code, 1 docs)"
    mixed = describe(["src/a/x.py", "tests/test_x.py", "docs/b.md", "conf/c.toml"],
                     {"src/a/x.py": 5, "tests/test_x.py": 5, "docs/b.md": 5, "conf/c.toml": 5})
    assert mixed == "conf/ + docs/ + 2 more (c, b, x +1) · 4 files (2 code, 1 config, 1 docs)"
