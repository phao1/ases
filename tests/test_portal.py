import json
import os
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
from itertools import pairwise
from pathlib import Path, PurePosixPath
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
    path.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8", newline="\n")


def run_portal(root, *args):
    result = subprocess.run([sys.executable, str(REPO / "scripts/build_portal.py"),
                             "--root", str(root), "--now", NOW, *args],
                            cwd=REPO, capture_output=True, text=True, check=True, encoding="utf-8")
    return Path(result.stdout.strip())


def payload(document):
    match = re.search(r'<script type="application/json" id="data">(.*?)</script>', document, re.S)
    assert match
    return match[1]


@pytest.fixture
def portal_status(tmp_path, monkeypatch):
    monkeypatch.delenv("ASES_RUNS_DIR", raising=False)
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
        encoding="utf-8", newline="\n",
    )
    (root / "docs/results").mkdir()
    (root / "docs/results/R2-report.md").touch()
    return root, tasks, rows


def test_builds_without_runs(portal_status):
    path = run_portal(portal_status)
    assert path == portal_status / "docs/portal/index.html"
    document = path.read_text(encoding="utf-8")
    data = json.loads(payload(document))
    assert "ASES 技术门户" in document and "2026-12-02 12:30:45+08:00" in document
    assert "experiment-copy-optimization" in document and "复制脱敏优化报告" in document
    assert "experiment-download-dsh" in document and "下载 DSH 本地分析包" in document
    assert "experiment-analysis-prompt" in document and "查看本次分析提示词" in document
    assert "experiment-optimization-text" in document and "data-report-id" in document
    assert "navigator.clipboard.writeText(report.text)" in document and "body.select()" in document
    assert "data-analysis-status" in document and "data-analysis-source" in document
    assert "data-request-id" in document and "data-plan-digest" in document and "data-job-id" in document
    assert "/diagnostics.zip" not in document and "/diagnostics.txt" not in document
    assert EMPTY in document and "续跑监控" in document and "不同大小的仓库试跑" in document
    assert data["spend_usd"] is data["watcher"] is None
    assert all(not ratio["groups"] for ratio in data["ratios"])
    assert all(exp["rows"] is None and exp["ledger_usd"] is None for exp in data["experiments"])
    assert all(not ratio["tasks"] for ratio in data["task_comparisons"])
    assert data["launched_jobs"] == []
    assert {item["id"] for item in data["task_comparisons"]} >= {"R1", "R2", "S1"}
    for name in ("架构图", "关键技术", "评测任务", "设计与进展", "离线报告", "逐题对比", "汇总统计"):
        assert name in document
    assert "ases portal serve" in document and "全仓分头审计" in document
    assert "没有收录逐题结果或仓库任务" in document and "数据生成于" in document
    assert re.findall(r'role="tab" id="tab-([^"]+)"', document) == [
        "launch", "reports", "architecture", "techniques", "design", "comparison", "dashboard",
    ]
    assert all(label not in document for label in ("任务与对比", "发起与跟踪", "本机快照对比"))
    assert 'id="glossary-search"' in document and 'id="glossary-section"' in document


def test_launch_batch_markup_and_copy(portal_status):
    document = run_portal(portal_status).read_text(encoding="utf-8")
    for copy in ("平台预设实验", "平台自选评测", "本机评测集", "自己的仓库", "先试 3 题", "100K 对 200K", "200K 对 1M", "自定义",
                 "连接断开，正在重试", "继续剩余题目", "重试运行故障", "题数太少，不下结论", "下载结果压缩包"):
        assert copy in document
    assert re.findall(r'name="suite-source" value="([^"]+)"', document) == [
        "experiment", "eval-platform", "local", "compare",
    ]
    assert 'name="suite-source" value="experiment" checked' in document
    assert 'name="launch-mode"' not in document
    assert "实验是什么" in document and "只回答一次" in document
    assert re.search(r'name="amount" value="3" checked', document)
    assert re.search(r'<form id="launch-form" [^>]*hidden', document)
    assert 'id="batch-matrix" class="table-wrap batch-tables" role="region"' in document
    assert 'id="batch-model-result" class="launch-wide" role="status"' in document
    assert re.search(r'<details class="launch-advanced">\s*<summary>更多设置</summary>.*?'
                     r'id="batch-techniques".*?</details>', document, re.DOTALL)
    assert '<p id="batch-job-techniques" hidden>' in document
    assert 'class="launch-preview"' in document
    assert 'setTimeout(refresh, 2000)' in document
    glossary = json.loads(payload(document))["glossary"]
    assert {"实验", "评测任务", "离线报告", "评测集", "内核", "模型", "批量任务"} <= glossary["terms"].keys()
    assert "不能再查文件或改代码" in glossary["groups"]["B0"]["explain"]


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
    assert f'{pairs["B"]["delta"] * 100:+.1f} 个百分点</strong>' in document
    assert "ASES 与 单 Agent · 大窗口 的成功率之差" in document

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
    for private in ("balance=", BALANCE_MARKER, KEY_MARKER, "/home/", EMAIL_MARKER, str(root)):
        assert private not in document
    assert not re.search(r"\bsk-[\w-]+", document)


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
    assert any("判定线 −3 个百分点" in svg for svg in charts)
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


def test_content_schema_sources_and_generated_design(portal_status):
    design_out = portal_status / "design.md"
    document = run_portal(portal_status, "--design-out", str(design_out)).read_text(encoding="utf-8")
    snapshot = json.loads(payload(document))
    content = json.loads((REPO / "docs/portal/content.json").read_text(encoding="utf-8"))
    assert snapshot["content"] == content

    def nonempty_text(value):
        assert isinstance(value, str) and value.strip()

    def text_list(values, minimum=1, maximum=None):
        assert isinstance(values, list) and len(values) >= minimum
        assert maximum is None or len(values) <= maximum
        for value in values:
            nonempty_text(value)

    def paths_exist(paths):
        for path in paths:
            relative = PurePosixPath(path.split("#", 1)[0])
            assert not relative.is_absolute() and ".." not in relative.parts
            assert (REPO / relative).is_file(), path

    def check_evidence(references):
        assert isinstance(references, list) and references
        for evidence in references:
            text_list(list(evidence.values()), 2, 2)
            ref = evidence["ref"]
            if ref.startswith("snapshot:"):
                metric = snapshot
                for key in ref.removeprefix("snapshot:").split("/"):
                    if isinstance(metric, list):
                        metric = next(item for item in metric
                                      if key in (item.get("id"), item.get("label"), item.get("group"), item.get("second")))
                    else:
                        metric = metric[key]
                assert type(metric) in (int, float)
            else:
                assert ref.startswith("docs/")
                paths_exist([ref])

    layers = {layer["id"] for layer in content["layers"]}
    modules = {module["id"]: module for module in content["modules"]}
    techniques = {tech["id"]: tech for tech in content["techniques"]}
    assert len(layers) == len(content["layers"]) == 7
    assert len(modules) == len(content["modules"])
    assert len(techniques) == len(content["techniques"]) == 8
    assert [tech["id"] for tech in techniques.values() if tech.get("role") == "foundation"] == ["invariant"]
    assert {module["status"] for module in modules.values()} == {"done", "partial", "todo"}
    assert {tech["verification"] for tech in techniques.values()} <= {"verified", "implemented", "partial", "todo"}
    question_ids = {q["id"] for q in content["questions"]}
    assert question_ids == set(range(1, len(question_ids) + 1))
    for tech in techniques.values():
        assert tech["questions"] and set(tech["questions"]) <= question_ids
        text_list(tech["done"])
        text_list(tech["gaps"])
        for rel in tech["related"]:
            nonempty_text(rel["work"])
            nonempty_text(rel["difference"])
    assert set().union(*(tech["questions"] for tech in techniques.values())) == question_ids
    for module in modules.values():
        assert module["layer"] in layers and module["kind"] in layers
        for field in ("title", "subtitle"):
            nonempty_text(module[field])
        text_list(module["what"], 2, 4)
        text_list(module["why"], 1, 2)
        text_list(module["algorithm"], 0)
        text_list(module["code"])
        paths_exist(module["code"])
        check_evidence(module["evidence"])
        text_list(module["techniques"])
        for key in module["techniques"]:
            assert module["id"] in techniques[key]["modules"]
    for tech in techniques.values():
        for field in ("title", "subtitle", "scope", "problem", "why", "limitation"):
            nonempty_text(tech[field])
        text_list(tech["algorithm"])
        text_list(tech["code"])
        paths_exist(tech["code"])
        check_evidence(tech["evidence"])
        text_list(tech["modules"])
        for key in tech["modules"]:
            assert tech["id"] in modules[key]["techniques"]
        diagram = tech["diagram"]
        nonempty_text(diagram["caption"])
        if diagram["kind"] == "flow":
            text_list(diagram["labels"], 3, 3)
        else:
            assert diagram["kind"] == "bars"
            text_list(diagram["labels"], 2, 2)
            assert len(diagram["values"]) == len(diagram["totals"]) == 2
            assert all(0 <= n <= total and total > 0
                       for n, total in zip(diagram["values"], diagram["totals"], strict=True))
    edges = set()
    for source, target, *label in content["edges"]:
        assert source in modules and target in modules and source != target
        assert (source, target) not in edges
        text_list(label, 0, 1)
        edges.add((source, target))
    assert edges >= {
        ("gateway", "ledger"), ("ledger", "fuse"), ("graph", "map"), ("graph", "partition"),
        *(("loop", target) for target in ("compose", "tools", "expert", "sweep", "delegate")),
    }
    diagram = ET.fromstring(re.search(r'<svg id="module-edges".*?</svg>', document, re.S)[0])
    assert {(edge.get("data-from"), edge.get("data-to")) for edge in diagram.findall(f"{SVG}path")} == edges
    animated = set()
    for flow in content["flows"].values():
        assert len(flow) > 3
        for step in flow:
            assert step["module"] in modules
            nonempty_text(step["caption"])
        animated.update(pairwise(step["module"] for step in flow))
    assert edges <= animated
    design = content["design"]
    for key in ("overview", "milestones", "findings", "next"):
        for item in design[key]:
            check_evidence(item["evidence"])
            fields = ("goal", "method", "acceptance", "dependency") if key == "next" else ("text",)
            for field in ("title", *fields):
                nonempty_text(item[field])
    text_list(design["snapshot"])
    for item in design["metrics"]:
        check_evidence(item["evidence"])
        for field in ("title", "how", "now", "pass", "goal"):
            nonempty_text(item[field])
    assert [item["title"] for item in design["metrics"] if item.get("north_star")] == ["等效能力差"]
    text_list(design["metric_notes"])
    assert 'class="north-star-badge">核心指标</span>等效能力差' in document
    assert design_out.read_bytes() == (REPO / "docs/08-ASES总体设计与路线.md").read_bytes()


@pytest.fixture
def comparisons(portal_status):
    root = portal_status
    exp, origin = root / "runs/r2-final", root / "runs/r2"
    private = f'{KEY_MARKER} {EMAIL_MARKER} {HOME_MARKER} "available_balance": "{BALANCE_MARKER}"'
    task = Task("qa.with-dot", "T6", 100, 740_000, f"Relate both symbols </script>. {private}",
                k=2, meta={"violations": ["shop.tax.changed", "shop.fees.changed"],
                           "patch": [{"old": "RAW_PATCH_MARKER"}]},
                hidden_tests={"untouched.py": "HIDDEN_TEST_MARKER"})
    private_task = Task("formal-task", "T2", 4004, 740_000, "FORMAL_PROMPT_MARKER", answer=91919)
    write_jsonl(root / "bench/tasks.jsonl", [task, private_task])
    write_json(exp / "exp.json", {"tasks": "bench/tasks.jsonl", "combined_from": ["runs/r2:C"]})
    parent = "C-qa.with-dot-r0"
    control = "B-qa.with-dot-r0"
    c_final = RunResult(task.id, "C", parent, True, f"Rechecked the source. {private}\n"
                        "**ANSWER=shop.tax.changed,\nshop.fees.changed**", secs=7.5, cost_usd=.0042, n_calls=4,
                        meta={"window": 200_000, "source_exp": str(origin), "map_tokens": 596, "trace": [
                            {"step": 0, "action": "ask_region", "args": {"region": "r1", "question": f"Read <b> {private}"}},
                            {"step": 1, "action": "read_symbol", "args": {"symbol": "shop.tax.changed"}},
                            {"step": 2, "action": "answer", "value": ["shop.tax.changed", "shop.fees.changed"]},
                        ]})
    write_jsonl(exp / "results.jsonl", [
        RunResult(task.id, "C", parent, False, "OLD_ATTEMPT_MARKER", error="infra: upstream"),
        RunResult(task.id, "B", control, False, "ANSWER=shop.tax.changed", secs=10, cost_usd=.05, n_calls=451,
                  meta={"grade_detail": "precision=1.000, recall=0.500, F1=0.667, missed=['fees'], extra=[]"}),
        c_final, RunResult(private_task.id, "C", "C-formal-task-r0", True, "FORMAL_ANSWER_MARKER"),
    ])
    ledger = Ledger(origin / "ledger.jsonl")
    ledger.set_attempt_start(parent, 10)
    ledger.record({"run_id": parent, "ts": 1, "prompt_tokens": 594_991, "status": 402})
    # Log completion order differs from call order for parallel workers.
    ledger.record({"run_id": parent + ".expert", "ts": 11, "prompt_tokens": 139_980, "completion_tokens": 10})
    ledger.record({"run_id": parent, "ts": 10, "prompt_tokens": 31, "completion_tokens": 2})
    ledger.record({"run_id": parent + ".w1", "ts": 12, "prompt_tokens": 200_001, "completion_tokens": 97,
                   "status": 400, "rejected": True})
    ledger.record({"run_id": parent + ".lead", "ts": 13, "status": 200, "unmetered": True})
    ledger.record({"run_id": parent + "0.expert", "ts": 14, "prompt_tokens": 111_111})
    merged = Ledger(exp / "ledger.jsonl")
    merged.record({"run_id": parent, "ts": 1, "prompt_tokens": 594_991, "status": 402})
    for index in range(451):
        merged.record({"run_id": control, "ts": 10 + index, "prompt_tokens": 740_120 if index == 300 else 800,
                       "completion_tokens": 5, "provider_message": "RAW_LEDGER_MARKER"})
    return root


def test_same_task_comparison_is_attempt_scoped_bounded_and_public(comparisons):
    document = run_portal(comparisons).read_text(encoding="utf-8")
    block = payload(document)
    data = json.loads(block)
    r2 = next(ratio for ratio in data["task_comparisons"] if ratio["id"] == "R2")
    assert len(r2["tasks"]) == 1
    case = r2["tasks"][0]
    assert (case["id"], case["type"], case["k"]) == ("qa.with-dot", "T6", 2)
    assert "Relate both symbols </script>" in case["prompt"]
    assert case["truth"] == ["shop.tax.changed", "shop.fees.changed"]
    c, b = sorted(case["attempts"], key=lambda row: row["group"], reverse=True)
    assert c["status"] == "pass" and b["status"] == "fail"
    assert b["audit_counts"] == [1, 0]
    assert c["answer"] == "ANSWER=shop.tax.changed, shop.fees.changed"
    assert (c["calls"], c["usd"], c["seconds"], c["window"]) == (4, .0042, 7.5, 200_000)
    assert (c["call_count"], c["max_delivered"], c["unmetered"], c["map_tokens"]) == (4, 139_990, 1, 596)
    assert c["series"] == [[1, 33, "delivered"], [2, 139_990, "delivered"], [3, 200_098, "rejected"],
                           [4, None, "unmetered"]]
    assert [(item["step"], item["action"]) for item in c["trace"]] == [
        (1, "ask_region"), (2, "read_symbol"), (3, "answer")]
    assert "Read <b>" in c["trace"][0]["detail"]
    assert b["call_count"] == 451 and len(b["series"]) == 400 and b["max_delivered"] == 740_125
    assert {1, 301, 451} <= {call[0] for call in b["series"]}
    assert '<section id="comparison" role="tabpanel"' in document
    assert 'id="replay-title">逐次查看模型用量' in document
    assert 'id="trace-title">ASES 的解题步骤' in document

    chart_guides = []
    for run in (c, b):
        svg = ET.fromstring(run["chart"])
        _, _, width, height = map(float, svg.attrib["viewBox"].split())
        bars = []
        guides = {p.attrib["class"]: p.attrib["d"] for p in svg.findall(f"{SVG}path")}
        for mark in svg.findall(f"{SVG}path"):
            if not mark.attrib["class"].startswith("call-bar "):
                continue
            stroke = float(mark.attrib["stroke-width"])
            for x, y, top in re.findall(r"M([\d.]+) ([\d.]+)(?:V([\d.]+)|v-3)", mark.attrib["d"]):
                xx, bottom = float(x), float(y)
                yy = float(top) if top else bottom - 3
                assert 0 <= xx - stroke / 2 <= xx + stroke / 2 <= width
                assert 0 <= yy <= bottom <= height
                bars.append((x, y, top))
        assert len(bars) == len(run["series"])
        assert "stroke-dasharray" not in run["chart"]
        chart_guides.append((guides["call-small"], guides["call-window"]))
    assert chart_guides[0][0] == chart_guides[0][1] == chart_guides[1][0] != chart_guides[1][1]
    assert len(block.encode("utf-8")) <= 1_500_000 and "<" not in block
    for marker in (KEY_MARKER, EMAIL_MARKER, HOME_MARKER, BALANCE_MARKER, "RAW_PATCH_MARKER",
                   "RAW_LEDGER_MARKER", "HIDDEN_TEST_MARKER", "OLD_ATTEMPT_MARKER", "FORMAL_PROMPT_MARKER",
                   "FORMAL_ANSWER_MARKER", "formal-task"):
        assert marker not in document


def write_launched_report(directory, index, *, diff="", private="", status="completed", takeaway="C 通过测试。"):
    job_id = f"job-{index:02}"
    path = directory / job_id
    test = {"exit_code": 0, "output": f"测试输出 {private}", "timed_out": False, "success": True}
    group = {
        "group": "C", "status": "pass", "window": 30_000, "calls": 1, "call_count": 1, "seconds": 4.75,
        "usd": .002, "unmetered": 0, "max_delivered": 7000, "window_compliant": True,
        "series": [[1, 7000, "delivered"]], "map_tokens": 83,
        "trace": [{"step": 1, "action": "read_symbol", "detail": f"example.fn {private}"}], "trace_count": 1,
        "answer": f"已修复。 {private}", "test": test, "files_changed": ["example.py"],
        "diff_stat": f"example.py | 2 +- {private}", "diff": diff, "diff_truncated": False,
        "chart": '<svg onload="RAW_CHART_MARKER"/>', "call_series": [{"message": "RAW_LEDGER_MARKER"}],
    }
    write_json(path / "report.json", {
        "id": job_id, "status": status, "takeaway": takeaway, "baseline": test, "groups": [group],
        "spec": {"source": f"仓库 {index}", "mode": "edit", "small_window": 30_000, "big_window": 40_000,
                 "prompt": f"修复 example.fn </script>。 {private}", "test_command": "RAW_TEST_COMMAND",
                 "repo": "/var/private/RAW_SOURCE_PATH", "api_key": "RAW_API_FIELD"},
    })
    write_json(path / "job.json", {"finished_at": 1000 + index})
    return path


def test_static_portal_includes_latest_finished_launched_jobs(portal_status, monkeypatch):
    root = portal_status
    portal_jobs = root / "runs/portal-jobs"
    cli_jobs = root / "runs/compare"
    override = root / "custom-runs"
    monkeypatch.setenv("ASES_RUNS_DIR", str(override))
    absolute_paths = ("/tmp/private/example.py", "/opt/tasks/custom", r"C:\Data\private\example.py",
                      "file:///var/private/example.py")
    private = " ".join((KEY_MARKER, EMAIL_MARKER, HOME_MARKER, *absolute_paths, "DEEPSEEK_API_KEY=RAW_KEY_VALUE"))
    diff = f"diff --git a/example.py b/example.py\n+{private}\n+" + "中文行\n" * 2200
    cli_job = write_launched_report(cli_jobs, 21, diff=diff, private=private, takeaway="C 通过测试。")
    (cli_job / "job.json").unlink()
    os.utime(cli_job / "report.json", (1021, 1021))
    write_launched_report(override / "compare", 20, takeaway="C delivered up to 7,000 tokens per call.")
    for i in reversed(range(20)):
        write_launched_report(portal_jobs, i)
    write_launched_report(portal_jobs, 22, status="running")
    invalid = portal_jobs / "invalid" / "report.json"
    invalid.parent.mkdir()
    invalid.write_text("[incomplete JSON", encoding="utf-8", newline="\n")

    document = run_portal(root).read_text(encoding="utf-8")
    block = payload(document)
    jobs = json.loads(block)["launched_jobs"]
    assert [job["id"] for job in jobs] == [f"job-{i:02}" for i in range(21, 1, -1)]
    job = jobs[0]
    assert job["takeaway"] == "C 通过测试。" and job["source"] == "仓库 21"
    assert "C 通过测试" in jobs[1]["takeaway"] and "≤ 30K 小窗" in jobs[1]["takeaway"]
    assert any(item["source"] == "仓库 19" for item in jobs)
    assert "修复 example.fn </script>。" in job["prompt"] and "<" not in block
    c = job["groups"][0]
    assert (c["group"], c["answer"].split()[0], c["seconds"], c["window_compliant"]) == ("C", "已修复。", 4.75, True)
    assert c["diff"].startswith("diff --git a/example.py b/example.py")
    assert 19_990 <= len(c["diff"].encode("utf-8")) <= 20_000 and c["diff_truncated"]
    assert c["trace"][0]["action"] == "read_symbol" and c["trace"][0]["detail"].startswith("example.fn")
    assert c["series"] == [[1, 7000, "delivered"]]
    assert ET.fromstring(c["chart"]).tag == f"{SVG}svg"
    for marker in (KEY_MARKER, EMAIL_MARKER, HOME_MARKER, *absolute_paths, "RAW_KEY_VALUE", "RAW_API_FIELD",
                   "RAW_SOURCE_PATH", "RAW_CHART_MARKER", "RAW_LEDGER_MARKER", "RAW_TEST_COMMAND"):
        assert marker not in document
    assert len(block.encode("utf-8")) <= 1_500_000


def test_static_portal_discovers_imported_experiments_and_jobs(portal_status):
    root = portal_status
    bundle = root / "runs/imported/transferred"
    exp = bundle / "r1"
    write_json(exp / "exp.json", {"tasks": "tasks.jsonl"})
    write_jsonl(exp / "tasks.jsonl", [Task("transfer-task", "T2", 1, 500, "")])
    write_jsonl(exp / "results.jsonl", [RunResult("transfer-task", "C", "C-transfer-task-r0", True)])
    Ledger(exp / "ledger.jsonl").record({"cost_usd": .04})
    write_launched_report(bundle / "compare", 21)
    write_launched_report(bundle.parent / ".ases-import-temporary/compare", 22)

    data = json.loads(payload(run_portal(root).read_text(encoding="utf-8")))
    imported = [item for item in data["experiments"] if item["path"].startswith("runs/imported/")]
    assert imported == [{"path": "runs/imported/transferred/r1",
                         "rows": 1, "ok": 1, "failed": 0, "infra": 0, "ledger_usd": .04}]
    r1 = next(ratio for ratio in data["ratios"] if ratio["id"] == "R1")
    assert r1["exp"] == imported[0]["path"] and r1["groups"][0]["outcome"]["successes"] == 1
    assert [job["id"] for job in data["launched_jobs"]] == ["job-21"]


def test_comparison_export_reduces_large_snapshot(portal_status):
    root = portal_status
    exp = root / "runs/r2-final"
    tasks = [Task(f"sample{i:03}", "T2", 101, 740_000, "分析输入与输出" * 800, answer=34) for i in range(120)]
    write_jsonl(root / "bench/tasks.jsonl", tasks)
    write_json(exp / "exp.json", {"tasks": "bench/tasks.jsonl"})
    write_jsonl(exp / "results.jsonl", [
        RunResult(task.id, "C", f"C-{task.id}-r0", True, "ANSWER=34") for task in tasks
    ])
    write_launched_report(root / "runs/portal-jobs", 0, diff="+" + "中" * 7000)
    block = payload(run_portal(root).read_text(encoding="utf-8"))
    data = json.loads(block)
    assert data["comparison_export"] is True
    assert len(block.encode("utf-8")) <= 1_500_000
    exported = next(item for item in data["task_comparisons"] if item["id"] == "R2")
    assert len(exported["tasks"]) == exported["task_count"] == len(tasks)
    assert all(0 < len(case["prompt"]) < 4500 and case["truth"] == 34 for case in exported["tasks"])
    run = data["launched_jobs"][0]["groups"][0]
    assert run["diff_truncated"] and 0 < len(run["diff"].encode("utf-8")) <= 8000


def test_snapshot_uses_glossary_and_omits_old_labels(synthetic):
    document = run_portal(synthetic[0]).read_text(encoding="utf-8")
    data = json.loads(payload(document))
    glossary = json.loads((REPO / "docs/portal/glossary.json").read_text(encoding="utf-8"))
    assert data["glossary"] == glossary
    for round in data["ratios"]:
        assert round["label"] == glossary["rounds"][round["id"]]["name"]
        assert set(round["task_types"]) <= glossary["task_types"].keys()
        assert {group["group"] for group in round["groups"]} <= glossary["groups"].keys()
        assert {pair["second"] for pair in round["comparisons"]} <= glossary["groups"].keys()
    for round in data["task_comparisons"]:
        assert round["label"] == glossary["rounds"][round["id"]]["name"]
        for task in round["tasks"]:
            assert task["type"] in glossary["task_types"]
            assert {attempt["group"] for attempt in task["attempts"]} <= glossary["groups"].keys()
    assert "launched" in glossary["rounds"]
    for label in ("实验组 C", "对照组 B", "参照组 A", "消融组 C1", "同窗参照 A / 消融 C1",
                  "R1 · 100K → 200K", "R1 · 100K→200K", "T6 全仓审计", "最大已计量交付",
                  "账本调用明细", "地图估算", "对照组路径"):
        assert label not in document
    assert 'id="glossary-section"' in document and 'id="glossary-open"' in document
    assert 'class="code-tag">B</small>' in document


def test_round_overview_uses_latest_scored_rows_and_all_attempt_tokens(portal_status):
    root = portal_status
    exp = root / "runs/r1"
    tasks = [Task("question", "T2", 101, 150_000, "问题", answer=1),
             Task("change", "T1", 101, 150_000, "修复")]
    write_jsonl(root / "bench/tasks.jsonl", tasks)
    write_json(exp / "exp.json", {"tasks": "bench/tasks.jsonl"})
    ledger = Ledger(exp / "ledger.jsonl")

    def row(group, task, success, calls, spend, seconds, repeat=0):
        run = f"{group}-{task}-r{repeat}"
        ledger.set_attempt_start(run, 10)
        ledger.record({"run_id": run, "ts": 1, "prompt_tokens": 501_001, "completion_tokens": 1})
        delivered = []
        for index, (prompt, completion, rejected) in enumerate(calls):
            ledger.record({"run_id": run + (".expert" if index and group == "C" else ""),
                           "ts": 10 + index, "prompt_tokens": prompt,
                           "completion_tokens": completion, "rejected": rejected})
            if not rejected:
                delivered.append(prompt + completion)
        return RunResult(task, group, run, success, cost_usd=spend, secs=seconds, n_calls=len(calls),
                         meta={"max_delivered_tokens": max(delivered)})

    write_jsonl(exp / "results.jsonl", [
        RunResult("question", "C", "C-question-r0", False, cost_usd=100),
        row("C", "question", True, [(11, 3, False), (101_000, 6, True)], .02, 5),
        row("C", "question", False, [(18, 2, False)], .04, 7, repeat=1),
        row("C", "change", True, [(22, 8, False), (4, 1, False)], .05, 10),
        RunResult("question", "C", "C-question-r2", False, error="infra: no provider", cost_usd=100),
        row("B", "question", False, [(39, 1, False)], .10, 21),
        row("B", "change", True, [(80, 20, False), (5, 2, False)], .12, 13),
    ])
    data = json.loads(payload(run_portal(root).read_text(encoding="utf-8")))
    c, b = data["ratios"][0]["groups"]
    assert [c["group"], b["group"]] == ["C", "B"]
    assert c["outcome"] == {"runs": 3, "successes": 2, "rate": 2 / 3}
    assert b["outcome"] == {"runs": 2, "successes": 1, "rate": .5}
    assert {key: (score["successes"], score["runs"]) for key, score in c["per_type"].items()} == {
        "T1": (1, 1), "T2": (1, 2),
    }
    assert c["infra"] == 1 and c["token_runs"] == c["valid_runs"] == 3
    assert c["mean_tokens"] == ((101_020 + 20) / 2 + 35) / 2
    assert (c["mean_calls"], c["mean_seconds"], c["usage"]["maximum"]) == (1.75, 8, 30)
    assert c["mean_usd"] == pytest.approx(.04)
    assert (b["mean_tokens"], b["mean_calls"], b["mean_seconds"], b["usage"]["maximum"]) == (73.5, 1.5, 17, 100)
    assert b["mean_usd"] == pytest.approx(.11)


def test_replay_classifies_calls_and_uses_original_attempt_for_old_version(portal_status):
    root = portal_status
    exp, original = root / "runs/r2-final", root / "runs/r2-v1"
    parent = "C-task.with-dot-r0"
    ledger = Ledger(original / "ledger.jsonl")
    ledger.set_attempt_start(parent, 10)
    for suffix, ts, prompt, reply, hit, cost in [
        (".expert", 11.5, 120, 15, 25, .002),
        (".lead", 15, 29, 10, 1, .001),
        (".index", 10, 9, 2, 0, .001),
        (".expert", 2, 100_000, 1, 0, 1),
        (".w2", 14, 99, 1, 0, .003),
        ("", 11, 31, 2, 0, .001),
        (".future", 16, 2, 1, 0, .001),
        ("1.expert", 17, 111_000, 1, 0, 1),
    ]:
        ledger.record({"ts": ts, "run_id": parent + suffix, "prompt_tokens": prompt, "completion_tokens": reply,
                       "cache_hit": hit, "cost_usd": cost, "provider_message": "RAW_REPLAY_MARKER"})
    for group, cost in (("B", .008), ("B0", .013)):
        Ledger(exp / "ledger.jsonl").record({"ts": 7, "run_id": group + "-task.with-dot-r0",
                                             "prompt_tokens": 200, "completion_tokens": 50, "cost_usd": cost})
    write_jsonl(root / "bench/tasks.jsonl", [Task("task.with-dot", "T2", 101, 900_000, "题目", answer=2)])
    write_json(exp / "exp.json", {"tasks": "bench/tasks.jsonl"})
    write_jsonl(exp / "results.jsonl", [
        RunResult("task.with-dot", "Cv1", "Cv1-task.with-dot-r0", True, n_calls=6,
                  meta={"source_exp": str(original), "trace": [{"step": 0, "action": "answer", "value": 2}]}),
        RunResult("task.with-dot", "B", "B-task.with-dot-r0", True, n_calls=1),
        RunResult("task.with-dot", "B0", "B0-task.with-dot-r0", True, n_calls=1),
    ])
    document = run_portal(root).read_text(encoding="utf-8")
    assert "RAW_REPLAY_MARKER" not in document
    data = json.loads(payload(document))
    case = next(item for item in data["task_comparisons"] if item["id"] == "R2")["tasks"][0]
    runs = {run["group"]: run for run in case["attempts"]}
    assert runs["Cv1"]["replay"] == [
        [0, "i", 9, 0, 11, 1_000_000],
        [1000, "o", 31, 0, 44, 2_000_000],
        [1500, "e", 120, 1, 179, 4_000_000],
        [4000, "w2", 99, 0, 279, 7_000_000],
        [5000, "l", 29, 1, 318, 8_000_000],
        [6000, "?", 2, 0, 321, 9_000_000],
    ]
    assert runs["Cv1"]["trace"][0]["action"] == "answer"
    assert runs["B"]["replay"] == [[0, "a", 200, None, 250, 8_000_000]]
    assert runs["B0"]["replay"] == [[0, "b", 200, None, 250, 13_000_000]]


@pytest.mark.skipif(sys.platform == "win32", reason="The legacy report rebuild command is a POSIX shell script")
def test_rebuild_reports_bash_syntax():
    script = REPO / "scripts/rebuild_reports.sh"
    subprocess.run(["bash", "-n", str(script)], check=True, cwd=REPO)
    assert script.read_text(encoding="utf-8").splitlines()[-1] == "$PY scripts/build_portal.py"


def test_replay_drops_zero_cost_upstream_failures():
    import sys
    sys.path.insert(0, str(REPO / "scripts"))
    from portal_replay import attempt_entries

    entries = [{"ts": 1.0, "status": 402, "prompt_tokens": 0, "completion_tokens": 0, "cost_usd": 0.0},
               {"ts": 2.0, "status": 200, "prompt_tokens": 10, "completion_tokens": 2, "cost_usd": 0.1},
               {"ts": 3.0, "status": 400, "prompt_tokens": 0, "completion_tokens": 0, "rejected": True}]
    assert [entry["ts"] for entry in attempt_entries(entries, 0.0)] == [2.0, 3.0]


def test_fidelity_funnels_aggregate_public_audit_runs(tmp_path):
    sys.path.insert(0, str(REPO / "scripts"))
    import build_portal

    exp = tmp_path / "runs" / "exp"
    exp.mkdir(parents=True)
    losses = {"never_visible": 0, "visible_not_surfaced": 0, "handoff_loss": 0, "retained_not_final": 0, "unknown": 0}

    def run(group, task, final, **lost):
        return {"group": group, "task_id": task, "task_type": "T6", "truth_items": 3,
                "funnel": {"s1": 3, "s2": None, "s3": None, "s4": final}, "final_extra_count": 0,
                "losses": losses | lost}

    (exp / "fidelity.json").write_text(json.dumps({"runs": {
        "C-a": run("C", "a", 3), "B-a": run("B", "a", 1, never_visible=2),
        "B-b": run("B", "b", 3), "Cv1-a": run("Cv1", "a", 0, unknown=3),
        "C-secret": run("C", "formal", 0, never_visible=3),
    }}), encoding="utf-8", newline="\n")
    tasks = [Task(id=name, type="T6", repo_seed=1, repo_tokens=1, prompt="") for name in ("a", "b")]
    funnels = build_portal.fidelity_funnels(exp, tmp_path, tasks, ["C", "B", "Cv1"])
    assert [(f.group, f.items, f.counts["final"], f.counts["never_visible"], f.runs) for f in funnels] == [
        ("C", 3, 3, 0, 1), ("B", 6, 4, 2, 2)]
    glossary = json.loads((REPO / "docs/portal/glossary.json").read_text(encoding="utf-8"))
    assert build_portal.funnel_takeaway(funnels, glossary) == "ASES 3 项全部写进答案；单 Agent · 大窗口 有 2 项没看到。"
    assert build_portal.fidelity_funnels(tmp_path / "runs" / "missing", tmp_path, tasks, ["C"]) == ()
