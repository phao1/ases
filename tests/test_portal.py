import json
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from unicodedata import east_asian_width

import pytest

from ases.bench.report import build_report
from ases.bench.schema import RunResult, Task, write_jsonl
from ases.ledger import Ledger


REPO = Path(__file__).resolve().parents[1]
NOW = "2026-12-02T12:30:45+08:00"
EMPTY = "数据未在本机生成"
BALANCE_MARKER = "9753.123"
KEY_MARKER = "sk-" + "synthetic-placeholder"
EMAIL_MARKER = "contact@example.test"
HOME_MARKER = "/home/synthetic/private"
SVG = "{http://www.w3.org/2000/svg}"


def write_json(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")


def run_portal(root, *args):
    result = subprocess.run([sys.executable, str(REPO / "scripts/build_portal.py"),
                             "--root", str(root), "--now", NOW, *args],
                            cwd=REPO, capture_output=True, text=True, check=True)
    return Path(result.stdout.strip())


def payload(document):
    match = re.search(r'<script type="application/json" id="data">(.*?)</script>', document, re.S)
    assert match
    return match[1]


@pytest.fixture
def portal_status(tmp_path):
    status = {
        "goal": "用有限上下文达到大窗口的等效能力 </script>",
        "budget_usd": 10,
        "tests_passing": 217,
        "ratios": [
            {"id": "R1", "label": "100K → 200K", "exp": "runs/r1", "small": 100_000, "big": 200_000},
            {"id": "R2", "label": "200K → 1M", "exp": "runs/r2-final", "small": 200_000, "big": 1_000_000},
        ],
        "groups": {"C": "ASES"},
        "experiments": [str(tmp_path / "runs/r2-final"), "runs/r2", "runs/r1"],
        "watcher_log": "runs/resume_when_funded.log",
        "roadmap": [
            {"item": "验证", "state": "done"},
            {"item": "续跑", "state": "running", "cost_usd": 3,
             "note": f"自动续跑 {EMAIL_MARKER} {HOME_MARKER}"},
        ],
        "codex_tasks": [{"id": "08", "title": "可视化门户", "state": "running"}],
        "scale_smoke": [
            {"label": "900K", "tokens": 899_006, "files": 33, "regions": 8, "index_s": 2.8,
             "region_directory_tokens": 182},
            {"label": "10M", "tokens": 9_999_160, "files": 2467, "regions": 87, "index_s": 43.9,
             "region_directory_tokens": 2432},
        ],
        "cost_estimates": [{"item": "试验估算", "usd": 3}],
    }
    write_json(tmp_path / "docs/portal/status.json", status)
    return tmp_path


@pytest.fixture
def synthetic(portal_status):
    root = portal_status
    exp = root / "runs/r2-final"
    tasks = [Task(f"q{i:02}", "T2" if i < 9 else "T6", 100, 740_000, "提示") for i in range(11)]
    tasks.append(Task("edit", "T1", 100, 740_000, "提示"))

    def row(group, task, success, rep=0, **kwargs):
        return RunResult(task.id, group, f"{group}-{task.id}-r{rep}", success, **kwargs)

    rows = [row("C", tasks[0], False, error="infra: earlier attempt", cost_usd=25)]
    for i, task in enumerate(tasks):
        rows.extend([
            row("C", task, i < 11, cost_usd=0.02, max_prompt_tokens=300_000, rejected_calls=1,
                meta={"max_delivered_tokens": 200_001 if i == 1 else 148_071}),
            row("B", task, i >= 6, cost_usd=0.08, meta={"max_delivered_tokens": 378_110}),
            row("B0", task, i >= 4, cost_usd=0.04, max_prompt_tokens=999_900 if i else 198_000),
            row("C1", task, i >= 9, cost_usd=0.04, meta={"unmetered_calls": int(i == 0)}),
        ])
    rows.extend([
        row("C", tasks[0], False, rep=1, cost_usd=0.14, meta={"max_delivered_tokens": 148_071}),
        row("B0", tasks[1], False, rep=1, max_prompt_tokens=1_400_000, error=f"infra: {KEY_MARKER}"),
        row("A", tasks[1], False, rejected_calls=1, max_prompt_tokens=290_000),
    ])
    write_jsonl(root / "bench/tasks.jsonl", tasks)
    write_jsonl(exp / "results.jsonl", rows)
    write_json(exp / "exp.json", {"tasks": "bench/tasks.jsonl", "combined_from": ["runs/r2"]})
    Ledger(exp / "ledger.jsonl").record({"cost_usd": 25})
    write_jsonl(root / "runs/r2/results.jsonl", rows)
    Ledger(root / "runs/r2/ledger.jsonl").record({"cost_usd": 9.00007})
    Ledger(root / "runs/pilot/ledger.jsonl").record({"cost_usd": 0.00003})
    (root / "runs/resume_when_funded.log").write_text(
        "[2026-12-01 22:00:00] waiting: 旧状态\n"
        f'[2026-12-02 12:15:00] waiting: available=True balance="CNY {BALANCE_MARKER}" '
        f"funded=False peak=True {KEY_MARKER} {EMAIL_MARKER} {HOME_MARKER}\n",
        encoding="utf-8",
    )
    (root / "docs/results").mkdir()
    (root / "docs/results/R2-report.md").touch()
    return root, tasks, rows


def test_builds_without_runs(portal_status):
    path = run_portal(portal_status)
    assert path == portal_status / "docs/portal/index.html"
    document = path.read_text(encoding="utf-8")
    data = json.loads(payload(document))
    assert "ASES 进展门户" in document and "2026-12-02 12:30:45+08:00" in document
    assert EMPTY in document and "续跑监控" in document and "规模冒烟测试" in document
    assert data["spend_usd"] is data["watcher"] is None
    assert all(not ratio["groups"] for ratio in data["ratios"])
    assert all(exp["rows"] is None and exp["ledger_usd"] is None for exp in data["experiments"])


def test_portal_metrics_match_report(synthetic):
    root, tasks, rows = synthetic
    document = run_portal(root).read_text(encoding="utf-8")
    data = json.loads(payload(document))
    r2 = data["ratios"][1]
    markdown = build_report(tasks, rows, small_window=200_000, big_window=1_000_000)

    def report_row(second):
        line = next(line for line in markdown.splitlines() if line.startswith(f"| Overall | C vs {second} |"))
        return [cell.strip() for cell in line.split("|")[3:-1]]

    verdicts = {
        "inconclusive": "inconclusive (CI crosses margin)",
        "insufficient pairs": "pilot (n<10): no verdict",
    }
    pairs = {comp["second"]: comp for comp in r2["comparisons"]}
    for second, comp in pairs.items():
        lo, hi = comp["ci"]
        verdict = verdicts.get(comp["verdict"], comp["verdict"])
        if verdict == "non-inferior" and second in {"B", "B0"}:
            verdict += " (ECC holds at this sample)"
        expected = [str(comp["pairs"]), f'{comp["rate_c"]:.0%} / {comp["rate_second"]:.0%}',
                    *(str(comp[key]) for key in ("both", "neither", "first_only", "second_only")),
                    f'{comp["delta"] * 100:+.1f}', f"[{lo * 100:+.1f}, {hi * 100:+.1f}]",
                    f'{comp["sign_p"]:.2f}', verdict]
        assert report_row(second) == expected
    assert pairs["B0"]["pairs"] == 11 and pairs["A"]["pairs"] == 1
    assert f'{pairs["B"]["delta"] * 100:+.1f}pp</strong>' in document
    assert "ASES 相对 Pi@1M 的成功率差" in document

    groups = {group["group"]: group for group in r2["groups"]}
    assert list(groups)[0] == "C"
    assert groups["C"]["outcome"] == {"runs": 13, "successes": 11, "rate": 11 / 13}
    assert groups["C"]["per_type"]["T6"]["rate"] == 1
    assert groups["C"]["mean_usd"] == pytest.approx((11 * .02 + .08) / 12)
    assert groups["C"]["median_usd"] == pytest.approx(.02)
    assert r2["cost_ratio"] == pytest.approx(.25)
    assert groups["C"]["usage"]["maximum"] == 200_001
    assert groups["C"]["usage"]["over_window_rows"] == 1
    assert groups["B0"]["infra"] == 1 and groups["B0"]["window"] == 1_000_000
    assert groups["C1"]["usage"]["unmetered_calls"] == 1
    assert groups["A"]["usage"]["unknown_rows"] == 1
    assert r2["b0_prompt_tokens"] == 999_900 and r2["crosses_window"] is True

    merged = data["experiments"][0]
    assert merged["path"] == "runs/r2-final"
    assert merged["rows"] == len(rows) - 1
    assert merged["ok"] + merged["failed"] + merged["infra"] == merged["rows"]
    assert merged["infra"] == 1 and merged["ledger_usd"] == 25
    assert data["spend_usd"] == pytest.approx(9.0001)
    assert "已超过预算的 90%" in document
    assert '../results/R2-report.md' in document


def test_determinism_json_and_privacy(synthetic):
    root, _, _ = synthetic
    first = run_portal(root).read_bytes()
    second = run_portal(root, "--out", str(root / "another.html")).read_bytes()
    assert first == second
    document = first.decode("utf-8")
    block = payload(document)
    assert "<" not in block and "</script" not in block.lower()
    assert r"\u003c/script>" in block
    data = json.loads(block)
    assert data["goal"].endswith("</script>")
    assert data["watcher"] == {
        "timestamp": "2026-12-02 12:15:00",
        "status": "available=True funded=False peak=True",
    }
    assert "2026-12-02 12:15:00" in document and "旧状态" not in document and "waiting:" not in document
    for private in ("balance=", BALANCE_MARKER, "sk-", "/home/", EMAIL_MARKER, str(root)):
        assert private not in document


def test_figures_have_tables_and_bounded_svg_labels(synthetic):
    document = run_portal(synthetic[0]).read_text(encoding="utf-8")
    figures = re.findall(r"<figure\b.*?</figure>", document, re.S)
    assert sum('class="card hero"' in figure for figure in figures) == 1
    for figure in figures:
        element = ET.fromstring(figure)
        assert element.find("figcaption") is not None
        assert element.findtext("details/summary") == "表格视图"
        assert element.find("details/div/table") is not None

    charts = re.findall(r"<svg\b.*?</svg>", document, re.S)
    assert charts and any("bar-label" in svg for svg in charts)
    assert any("非劣界 −3pp" in svg for svg in charts)
    for markup in charts:
        svg = ET.fromstring(markup)
        _, _, width, height = map(float, svg.attrib["viewBox"].split())
        for label in svg.findall(f"{SVG}text"):
            x, y, size = (float(label.attrib[attr]) for attr in ("x", "y", "font-size"))
            length = size * sum(1 if east_asian_width(c) in {"F", "W"} else 0.6 for c in label.text)
            anchor = {"start": 0, "middle": 0.5, "end": 1}[label.attrib["text-anchor"]]
            assert 0 <= x - anchor * length <= x + (1 - anchor) * length <= width
            assert size / 2 <= y <= height - size / 2
        for hit in svg.findall(f"{SVG}rect"):
            assert float(hit.attrib["width"]) >= 24 and float(hit.attrib["height"]) >= 24
            assert hit.attrib["tabindex"] == "0" and hit.attrib["role"] == "img" and hit.attrib["aria-label"]
    assert not re.search(r'<(?:script|img|link)\b[^>]*\b(?:src|href)=', document)
    assert "innerHTML" not in document


def test_rebuild_reports_bash_syntax():
    script = REPO / "scripts/rebuild_reports.sh"
    subprocess.run(["bash", "-n", str(script)], check=True, cwd=REPO)
    assert script.read_text().splitlines()[-1] == "$PY scripts/build_portal.py"
